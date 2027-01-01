"""Follow requests, followers' feed, likes and comments."""
from bson import ObjectId
import re

from flask import request

def register(app, db, current_user, utcnow, hit, norm_mobile=lambda m: None):
    follows, posts, users = db["follows"], db["posts"], db["users"]
    likes, comments = db["likes"], db["comments"]
    VISIBLE = ["followers", "link"]
    blocks, reports = db["blocks"], db["reports"]

    def blocked(pid):
        """Everyone this user blocked, or who blocked them."""
        rows = blocks.find({"$or": [{"by": pid}, {"user": pid}]})
        return {r["user"] if r["by"] == pid else r["by"] for r in rows}

    def me():
        u = current_user()
        return u["profile_id"] if u else None

    def first_name(pid):
        u = users.find_one({"profile_id": pid}, {"name": 1})
        return ((u or {}).get("name", "").split() or ["An athlete"])[0]

    def body():
        d = request.get_json(silent=True)
        return d if isinstance(d, dict) else {}

    def visible_post(pid, key):
        p = posts.find_one({"_id": key})
        if not p:
            return None
        if p["user"] == pid:
            return p
        ok = follows.find_one({"_id": f"{pid}>{p['user']}", "accepted": True})
        return p if ok and p["visibility"] in VISIBLE else None

    def route(rule, method):
        def wrap(fn):
            def view(**kw):
                pid = me()
                if not pid:
                    return {"error": "Please sign in."}, 401
                # JSON only, so other websites cannot post with the user's cookie
                if method != "GET" and not request.is_json:
                    return {"error": "JSON body required"}, 400
                return fn(pid, **kw)
            app.add_url_rule(rule, f"social_{fn.__name__}", view, methods=[method])
            return fn
        return wrap

    @route("/api/follows", "GET")
    def list_follows(pid):
        def rows(query, other):
            return [{"id": f[other], "name": first_name(f[other])} for f in follows.find(query).limit(500)]
        return {"requests": rows({"to": pid, "accepted": False}, "from"),
                "followers": rows({"to": pid, "accepted": True}, "from"),
                "following": rows({"from": pid, "accepted": True}, "to")}

    @route("/api/follows", "POST")
    def request_follow(pid):
        if hit(f"follow:{pid}", 3600) > 30:
            return {"error": "Too many requests. Please try again later."}, 429
        other = str(body().get("profile_id") or "").strip()
        ref = str(body().get("ref") or "")        # a search result
        if ObjectId.is_valid(ref):
            other = (users.find_one({"_id": ObjectId(ref)}, {"profile_id": 1}) or {}).get("profile_id", "")
        # same answer whether or not the ID exists, so IDs cannot be probed
        if other != pid and other not in blocked(pid) and users.find_one({"profile_id": other}, {"_id": 1}):
            follows.update_one({"_id": f"{pid}>{other}"},
                               {"$setOnInsert": {"from": pid, "to": other, "accepted": False}}, upsert=True)
        return {"ok": True}

    TIERS = {"Bronze": 7, "Silver": 21, "Gold": 50}   # different days with a timed session

    def exercise_days(pid):
        days = {}
        for s in db["exercise_sessions"].find({"user": pid}, {"name": 1, "date": 1}):
            days.setdefault(s["name"], set()).add(s["date"])
        return {name: len(d) for name, d in days.items()}

    @route("/api/challenges", "GET")
    def challenges(pid):
        posted = {p["ref"]: p["id"] for p in posts.find({"user": pid, "kind": "badge"})}
        return {"tiers": TIERS, "days": exercise_days(pid), "posted": posted}

    @route("/api/challenges/post", "POST")
    def post_badge(pid):
        name, tier = str(body().get("name") or ""), str(body().get("tier") or "")
        if tier not in TIERS or exercise_days(pid).get(name, 0) < TIERS[tier]:
            return {"error": "Badge not earned yet."}, 400
        ref = f"{name}|{tier}"
        if not posts.find_one({"user": pid, "kind": "badge", "ref": ref}):
            new_id, now = "bdg-" + str(ObjectId()), utcnow()
            posts.insert_one({"_id": f"{pid}:{new_id}", "user": pid, "id": new_id, "kind": "badge", "ref": ref,
                              "date": now.date().isoformat(), "title": f"\U0001F3C5 {tier} badge: {name}",
                              "caption": f"Completed on {TIERS[tier]} different days.", "visibility": "followers",
                              "token": None, "snapshot": {}, "route": [], "created": now, "updated": now})
        return {"ok": True}

    @route("/api/people", "GET")
    def search(pid):
        """Name (partial), or an exact mobile number or profile ID. Never returns those private fields."""
        if hit(f"search:{pid}", 3600) > 120:
            return {"error": "Too many searches. Please try again later."}, 429
        q = request.args.get("q", "").strip()[:60]
        hidden = bool((users.find_one({"profile_id": pid}) or {}).get("hidden"))
        if len(q) < 3:
            return {"people": [], "hidden": hidden}
        match = [{"profile_id": q}, {"name": {"$regex": re.escape(q), "$options": "i"}, "hidden": {"$ne": True}}]
        mobile = norm_mobile(q)
        if mobile:
            match.append({"mobile": mobile, "hidden": {"$ne": True}})
        skip, people = blocked(pid) | {pid}, []
        for u in users.find({"$or": match}, {"profile_id": 1, "name": 1}).limit(40):
            if u["profile_id"] in skip:
                continue
            f = follows.find_one({"_id": f"{pid}>{u['profile_id']}"})
            people.append({"ref": str(u["_id"]), "name": u.get("name", "An athlete"),
                           "state": "" if not f else "Following" if f["accepted"] else "Requested"})
        return {"people": people[:20], "hidden": hidden}

    @route("/api/people/me", "PUT")
    def set_hidden(pid):
        users.update_one({"profile_id": pid}, {"$set": {"hidden": bool(body().get("hidden"))}})
        return {"ok": True}

    @route("/api/follows/<other>", "PUT")
    def accept(pid, other):
        follows.update_one({"_id": f"{other}>{pid}"}, {"$set": {"accepted": True}})
        return {"ok": True}

    @route("/api/follows/<other>", "DELETE")
    def remove(pid, other):
        """Unfollow, decline or remove a follower: ends the link in the direction given."""
        key = f"{pid}>{other}" if body().get("direction") == "following" else f"{other}>{pid}"
        follows.delete_one({"_id": key})
        return {"ok": True}

    @route("/api/feed", "GET")
    def feed(pid):
        ids = [f["to"] for f in follows.find({"from": pid, "accepted": True})] + [pid]  # own posts too, to see replies
        out = []
        for p in posts.find({"user": {"$in": ids}, "visibility": {"$in": VISIBLE}}).sort("created", -1).limit(50):
            s = p.get("snapshot", {})  # no route or location in the feed
            out.append({"key": p["_id"], "user": p["user"], "name": first_name(p["user"]), "title": p["title"], "date": p["date"], "caption": p.get("caption", ""),
                        "distance_m": s.get("distance_m"), "seconds": s.get("seconds"),
                        "likes": likes.count_documents({"post": p["_id"]}),
                        "liked": bool(likes.find_one({"_id": f"{p['_id']}|{pid}"})),
                        "comments": comments.count_documents({"post": p["_id"], "user": {"$nin": list(blocked(pid))}})})
        return {"items": out}

    @route("/api/feed/<key>/like", "PUT")
    def like(pid, key):
        if not visible_post(pid, key):
            return {"error": "Post not found."}, 404
        doc = f"{key}|{pid}"
        if body().get("liked"):
            likes.update_one({"_id": doc}, {"$set": {"post": key, "user": pid}}, upsert=True)
        else:
            likes.delete_one({"_id": doc})
        return {"ok": True}

    @route("/api/feed/<key>/comments", "GET")
    def list_comments(pid, key):
        if not visible_post(pid, key):
            return {"error": "Post not found."}, 404
        rows = comments.find({"post": key, "user": {"$nin": list(blocked(pid))}}).sort("created", 1).limit(200)
        return {"comments": [{"id": str(c["_id"]), "user": c["user"], "mine": c["user"] == pid,
                              "name": first_name(c["user"]), "text": c["text"]} for c in rows]}

    @route("/api/feed/<key>/comments", "POST")
    def add_comment(pid, key):
        text = str(body().get("text") or "").strip()[:300]
        if not visible_post(pid, key) or not text:
            return {"error": "Could not add the comment."}, 400
        if hit(f"comment:{pid}", 3600) > 60:
            return {"error": "Too many comments. Please try again later."}, 429
        comments.insert_one({"post": key, "user": pid, "text": text, "created": utcnow()})
        return {"ok": True}

    @route("/api/feed/<key>/comments/<cid>", "DELETE")
    def delete_comment(pid, key, cid):
        p = visible_post(pid, key)
        if not p or not ObjectId.is_valid(cid):
            return {"error": "Comment not found."}, 404
        query = {"_id": ObjectId(cid), "post": key}
        if p["user"] != pid:  # the post owner may delete any comment on it
            query["user"] = pid
        comments.delete_one(query)
        return {"ok": True}

    @route("/api/blocks", "GET")
    def list_blocks(pid):
        return {"blocked": [{"id": r["user"], "name": first_name(r["user"])} for r in blocks.find({"by": pid})]}

    @route("/api/blocks", "POST")
    def block(pid):
        other = str(body().get("profile_id") or "")
        if other != pid and users.find_one({"profile_id": other}, {"_id": 1}):
            blocks.update_one({"_id": f"{pid}>{other}"}, {"$set": {"by": pid, "user": other}}, upsert=True)
            follows.delete_many({"_id": {"$in": [f"{pid}>{other}", f"{other}>{pid}"]}})
        return {"ok": True}

    @route("/api/blocks/<other>", "DELETE")
    def unblock(pid, other):
        blocks.delete_one({"_id": f"{pid}>{other}"})
        return {"ok": True}

    @route("/api/reports", "POST")
    def report(pid):
        d = body()
        p = visible_post(pid, str(d.get("post") or ""))
        if not p:
            return {"error": "Post not found."}, 404
        if hit(f"report:{pid}", 3600) > 20:
            return {"error": "Too many reports. Please try again later."}, 429
        cid = str(d.get("comment") or "")
        c = comments.find_one({"_id": ObjectId(cid), "post": p["_id"]}) if ObjectId.is_valid(cid) else None
        target = c or p
        # keep a copy of the text, so it can be reviewed even if it is deleted later
        reports.insert_one({"by": pid, "about": target["user"], "post": p["_id"], "comment": cid if c else None,
                            "text": c["text"] if c else p["title"], "reason": str(d.get("reason") or "")[:300],
                            "created": utcnow(), "reviewed": False})
        return {"ok": True}

def cleanup(db, pid):
    """Call when an account is deleted."""
    db["blocks"].delete_many({"$or": [{"by": pid}, {"user": pid}]})
    db["reports"].delete_many({"by": pid})
    db["follows"].delete_many({"$or": [{"from": pid}, {"to": pid}]})
    mine = [p["_id"] for p in db["posts"].find({"user": pid}, {"_id": 1})]
    for name in ("likes", "comments"):
        db[name].delete_many({"$or": [{"user": pid}, {"post": {"$in": mine}}]})
