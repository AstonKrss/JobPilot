"""按用户画像、历史任务与今日剩余额度生成给 Agent 的一句建议。"""
from __future__ import annotations
from . import mission as mission_mod, store

def build(conn) -> dict:
    from ..db import match_repo, repo
    from . import cycle, settings as ap_settings
    goal=ap_settings.effective(conn)
    mission_mod.ensure_schema(conn)
    rid=goal.get("resume_id") or repo.get_default_resume_id(conn)
    profile=match_repo.get_current_profile(conn,rid) if rid else None
    cities=[c for c in (cycle.plan_cities(conn,goal) or []) if str(c).strip()]
    row=conn.execute("SELECT city,direction FROM autopilot_mission WHERE status='active' ORDER BY id DESC LIMIT 1").fetchone()
    hist_city,hist_dir=(row[0],row[1]) if row else ("","")
    dirs=mission_mod.profile_directions(profile or {},limit=3)
    direction=dirs[0]["name"] if dirs else (hist_dir or "")
    city=cities[0] if cities else (hist_city or "")
    if not city: city=str(((profile or {}).get("basic") or {}).get("current_city") or "")
    cap=int(goal.get("daily_greet") or 0)
    sent=store.sent_today(conn) if cap else 0
    remaining=max(0,cap-sent) if cap else 0
    count=max(1,min(remaining or cap or 5,50))
    chips=[]
    if city and direction:
        text=f"帮我投 {count} 个{city}{direction}岗位"
        placeholder=f"例如：帮我投 {count} 个{city}{direction}岗位"
        chips.append({"label":f"按画像投 {count} 个{city}{direction}","text":text})
        if len(cities)>1:
            chips.append({"label":f"{cities[1]}{direction}","text":f"帮我投 {count} 个{cities[1]}{direction}岗位"})
    elif direction:
        text=f"帮我投 {count} 个{direction}岗位"; placeholder="请补充目标城市，例如：城市 + 方向 + 数量"
        chips.append({"label":f"按画像投 {count} 个{direction}","text":text})
    else:
        text=""; placeholder="告诉我目标城市、岗位方向和数量"
    return {"city":city,"direction":direction,"count":count,"text":text,"placeholder":placeholder,"chips":chips,
            "source":{"resume_id":rid,"cities":cities,"daily_greet":cap,"sent_today":sent,"from_history":bool(row)}}
