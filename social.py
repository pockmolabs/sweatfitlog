from datetime import timedelta
"""Follow requests, followers' feed, likes and comments."""
from bson import ObjectId
import re

from flask import request

def register(app, db, current_user, utcnow, hit, norm_mobile=lambda m: None, sports=()):
    follows, posts, users = db["follows"], db["posts"], db["users"]
    likes, comments = db["likes"], db["comments"]
    VISIBLE = ["followers"]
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

    ready = []

    def ensure_social_indexes():
        if ready:
            return
        try:
            for name, keys in (("follows", "from"), ("follows", "to"), ("likes", "post"), ("comments", "post"),
                               ("blocks", "by"), ("blocks", "user"), ("challenges", "user"),
                               ("exercise_sessions", "user")):
                db[name].create_index(keys)
            # "Anyone with the link" was removed: those posts stay visible to followers only
            posts.update_many({"visibility": "link"}, {"$set": {"visibility": "followers", "token": None}})
            ready.append(True)
        except Exception:      # database briefly unavailable: try again on the next request
            app.logger.warning("social indexes not created yet")

    def names(ids):
        """First names for many users with one query."""
        found = {u["profile_id"]: (u.get("name", "").split() or ["An athlete"])[0]
                 for u in users.find({"profile_id": {"$in": list(set(ids))}}, {"profile_id": 1, "name": 1})}
        return {i: found.get(i, "An athlete") for i in ids}

    def route(rule, method):
        def wrap(fn):
            def view(**kw):
                pid = me()
                if not pid:
                    return {"error": "Please sign in."}, 401
                # JSON only, so other websites cannot post with the user's cookie
                if method != "GET" and not request.is_json:
                    return {"error": "JSON body required"}, 400
                ensure_social_indexes()
                return fn(pid, **kw)
            app.add_url_rule(rule, f"social_{fn.__name__}", view, methods=[method])
            return fn
        return wrap

    @route("/api/follows", "GET")
    def list_follows(pid):
        found = list(follows.find({"$or": [{"to": pid}, {"from": pid}]}).limit(1000))
        who = names([f["to"] if f["from"] == pid else f["from"] for f in found])

        def rows(mine, other, accepted):
            return [{"id": f[other], "name": who[f[other]]} for f in found if f[mine] == pid and f["accepted"] == accepted]
        return {"requests": rows("to", "from", False), "followers": rows("to", "from", True),
                "following": rows("from", "to", True)}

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

    LEVELS = ("Bronze", "Silver", "Gold", "Platinum", "Diamond")
    KMS = (5, 10, 25, 50, 100)
    HOURS = (1, 2, 5, 10, 20)        # every other sport, cricket included
    NAMES = {"walking": ("First Steps", "Street Strider", "Trail Walker", "Road Warrior", "Century Walker"),
             "running": ("Spark Runner", "Pace Setter", "Road Racer", "Endurance Ace", "Century Runner"),
             "cycling": ("Pedal Starter", "Chain Breaker", "Road Rider", "Tour Rider", "Century Cyclist")}
    challenges = db["challenges"]

    def ladder(sport):
        """Levels 1 and 2 are open from the start; each later one needs the level(s) before it."""
        label = sport.replace("_", " ").title()
        names = NAMES.get(sport) or [f"{label} {w}" for w in ("Rookie", "Regular", "Contender", "Champion", "Legend")]
        return [{"key": f"{sport}:{i}", "sport": sport, "name": names[i], "level": LEVELS[i], "kind": "total",
                 "target": (KMS if sport in NAMES else HOURS)[i], "unit": "km" if sport in NAMES else "hours",
                 "needs": [] if i < 2 else [f"{sport}:0", f"{sport}:1"] if i == 2 else [f"{sport}:{i - 1}"]}
                for i in range(5)]

    def event(key, sport, name, level, needs, target, unit, kind="single", legs=()):
        return {"key": key, "sport": sport, "name": name, "level": level, "needs": needs, "target": target,
                "unit": unit, "kind": kind, "legs": list(legs)}

    def multi(key, name, level, needs, legs, unit):      # every leg on the same day; swim in seconds, others metres
        return event(key, key, name, level, needs, len(legs), "legs in one day (" + unit + ")", "multi", legs)

    EVENTS = [
        event("5k", "running", "5K Dash", "Bronze", [], 5, "km in one run"),
        event("10k", "running", "10K Charger", "Silver", ["5k"], 10, "km in one run"),
        event("half", "running", "Half Marathon Hero", "Gold", ["running:1"], 21.1, "km in one run"),
        event("marathon", "running", "Marathon Legend", "Diamond", ["half"], 42.2, "km in one run"),
        event("ultra", "running", "Ultra Beast", "Diamond", ["marathon"], 50, "km in one run"),
        event("century", "cycling", "Century Ride", "Diamond", ["cycling:2"], 100, "km in one ride"),
        multi("duathlon", "Duathlon Dynamo", "Gold", ["running:0", "cycling:0"],
              [("running", 7500), ("cycling", 20000)], "run 7.5 km, ride 20 km"),
        multi("aquathlon", "Aquathlon Ace", "Silver", ["running:0"],
              [("swim", 900), ("running", 5000)], "swim 15 min, run 5 km"),
        multi("aquabike", "Aquabike Pro", "Silver", ["cycling:0"],
              [("swim", 900), ("cycling", 20000)], "swim 15 min, ride 20 km"),
        multi("triathlon", "Triathlon Titan", "Platinum", ["running:0", "cycling:1"],
              [("swim", 900), ("cycling", 20000), ("running", 5000)], "swim 15 min, ride 20 km, run 5 km"),
    ]

    def find_challenge(key):
        sport = key.split(":")[0]
        pool = EVENTS + (ladder(sport) if sport in sports else [])
        return next((d for d in pool if d["key"] == key), None)

    def claimed_keys(pid):
        return {c["key"] for c in challenges.find({"user": pid, "claimed": True, "key": {"$exists": True}})}

    def progress(c, loaded=None):
        d = find_challenge(c["key"])
        query = {"user": c["user"], "start": {"$gte": c["start"], "$lte": c["end"]}}
        if d["kind"] != "multi":
            query["type"] = d["sport"]
        if loaded is None:
            rows = list(db["gps_activities"].find(query, {"type": 1, "date": 1, "distance_m": 1, "seconds": 1}))
        else:
            rows = [r for r in loaded if c["start"] <= r["start"] <= c["end"]
                    and (d["kind"] == "multi" or r["type"] == d["sport"])]
        if d["kind"] == "multi":
            days = {}
            for r in rows:
                t = days.setdefault(r.get("date"), {})
                t[r["type"]] = t.get(r["type"], 0) + (r.get("seconds", 0) if r["type"] == "swim" else r.get("distance_m", 0))
            return max([sum(t.get(sport, 0) >= goal for sport, goal in d["legs"]) for t in days.values()], default=0)
        if d["kind"] == "single":
            return round(max([r.get("distance_m", 0) for r in rows], default=0) / 1000, 2)
        field, per = ("distance_m", 1000) if d["unit"] == "km" else ("seconds", 3600)
        return round(sum(r.get(field, 0) for r in rows) / per, 2)

    def mine(pid, cid):
        return challenges.find_one({"_id": ObjectId(cid), "user": pid}) if ObjectId.is_valid(cid) else None

    @route("/api/challenges", "GET")
    def list_challenges(pid):
        now = utcnow().replace(tzinfo=None)
        rows = {c["key"]: c for c in challenges.find({"user": pid, "key": {"$exists": True}})}
        done = claimed_keys(pid)
        shown = ["walking", "running", "cycling", request.args.get("sport", "cricket")]
        shown += [k.split(":")[0] for k in rows if ":" in k]
        defs = [d for sport in dict.fromkeys(shown) if sport in sports for d in ladder(sport)] + EVENTS
        loaded = list(db["gps_activities"].find(
            {"user": pid, "start": {"$gte": min(c["start"] for c in rows.values())}},
            {"type": 1, "date": 1, "distance_m": 1, "seconds": 1, "start": 1})) if rows else []
        shared = {p["ref"] for p in posts.find({"user": pid, "kind": "badge"}, {"ref": 1})}
        items = []
        for d in defs:
            c = rows.get(d["key"])
            if not c and not set(d["needs"]) <= done:
                continue          # locked challenges stay hidden until the earlier ones are claimed
            item = dict(d, locked=not set(d["needs"]) <= done, after=[find_challenge(k)["name"] for k in d["needs"]])
            if c:
                left = (c["end"].replace(tzinfo=None) - now).total_seconds()
                item.update(id=str(c["_id"]), progress=progress(c, loaded), claimed=c["claimed"],
                            days_left=int(left // 86400) + 1 if left > 0 else 0,
                            posted=str(c["_id"]) in shared)
            items.append(item)
        return {"items": items}

    @route("/api/challenges", "POST")
    def accept_challenge(pid):
        d = find_challenge(str(body().get("key") or ""))
        if not d:
            return {"error": "Unknown challenge."}, 400
        if not set(d["needs"]) <= claimed_keys(pid):
            return {"error": "Complete the earlier level first."}, 400
        if challenges.find_one({"user": pid, "key": d["key"]}):
            return {"error": "You already accepted this challenge."}, 400
        now = utcnow()
        challenges.insert_one({"user": pid, "key": d["key"], "claimed": False, "start": now, "end": now + timedelta(days=30)})
        return {"ok": True}

    @route("/api/challenges/<cid>/claim", "POST")
    def claim(pid, cid):
        c = mine(pid, cid)
        if not c or progress(c) < find_challenge(c["key"])["target"]:
            return {"error": "Challenge not completed yet."}, 400
        challenges.update_one({"_id": c["_id"]}, {"$set": {"claimed": True}})
        return {"ok": True}

    @route("/api/challenges/<cid>/post", "POST")
    def post_badge(pid, cid):
        c = mine(pid, cid)
        if not c or not c["claimed"]:
            return {"error": "Claim the badge first."}, 400
        if not posts.find_one({"user": pid, "kind": "badge", "ref": cid}):
            d, new_id, now = find_challenge(c["key"]), "bdg-" + str(ObjectId()), utcnow()
            posts.insert_one({"_id": f"{pid}:{new_id}", "user": pid, "id": new_id, "kind": "badge", "ref": cid,
                              "date": now.date().isoformat(), "title": f"\U0001F3C5 {d['name']}",
                              "caption": f"Completed the {d['level']} challenge: {d['target']} {d['unit']}.",
                              "visibility": "followers", "token": None, "snapshot": {}, "route": [],
                              "created": now, "updated": now})
        return {"ok": True}

    @route("/api/challenges/<cid>", "DELETE")
    def drop_challenge(pid, cid):
        c = mine(pid, cid)
        if c and not c["claimed"]:          # earned badges stay, so later levels stay unlocked
            challenges.delete_one({"_id": c["_id"]})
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
        found = list(posts.find({"user": {"$in": ids}, "visibility": {"$in": VISIBLE}},
                                {"route": 0}).sort("created", -1).limit(30))
        keys, hidden = [p["_id"] for p in found], blocked(pid)
        who = names([p["user"] for p in found])
        like_count, liked, comment_count = {}, set(), {}
        for row in likes.find({"post": {"$in": keys}}, {"post": 1, "user": 1}):
            like_count[row["post"]] = like_count.get(row["post"], 0) + 1
            if row["user"] == pid:
                liked.add(row["post"])
        for row in comments.find({"post": {"$in": keys}}, {"post": 1, "user": 1}):
            if row["user"] not in hidden:
                comment_count[row["post"]] = comment_count.get(row["post"], 0) + 1
        out = []
        for p in found:
            s = p.get("snapshot", {})  # no route or location in the feed
            k = p["_id"]
            out.append({"key": k, "user": p["user"], "name": who[p["user"]], "title": p["title"], "date": p["date"],
                        "caption": p.get("caption", ""), "distance_m": s.get("distance_m"), "seconds": s.get("seconds"),
                        "likes": like_count.get(k, 0), "liked": k in liked, "comments": comment_count.get(k, 0)})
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
