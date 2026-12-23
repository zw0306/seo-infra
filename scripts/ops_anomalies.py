#!/usr/bin/env python3
"""
ops_anomalies.py — Deterministic, zero-LLM rule-based ops anomaly detector.

Responsibility:
  Consumes `ga4_ops_query.py --report daily-brief --format json` output and
  optional `ops_log_reminders.py` scan results to surface actionable red/yellow
  flags (traffic drop, engagement drop, desktop/mobile gap, steep funnel drop-off,
  low cross-promo CTR, revenue drop, due/overdue review checkpoints) for weekly
  Telegram summaries and Markdown weekly reports.

Rules (conservative thresholds to suppress small-sample noise):
  1. traffic_drop       : sessions delta <= -25% (P0 🔴) or <= -15% (P1 🟡), prev >= 100
  2. engagement_drop    : engagementRate delta <= -8pp (🔴) or <= -5pp (🟡), curr sessions >= 100
  3. device_gap         : |desktop_eng - mobile_eng| >= 8pp (🟡), both >= 100 sessions
  4. funnel_steep_drop  : step drop >= 80% w/ prev >= 10 (🔴) or >= 60% w/ prev >= 50 (🟡)
  5. promo_low_ctr      : promo_impression >= 300 users & CTR < 0.30% (🟡)
  6. revenue_drop       : totalRevenue delta <= -25% (🔴) or <= -15% (🟡), prev >= $10
  7. overdue_review     : due/overdue `⏳ 待复盘` checkpoints in ops-log (🔴)
  8. low_ecpm_unit      : manual ad unit >= 25% of impressions & eCPM < 50% of site avg (🟡)
  9. low_fill_os        : top-country OS >= 20% of sessions (>=100) & imp/sess < 0.8 (🟡)
"""

from __future__ import annotations

from typing import Any

from ops_log_reminders import escape_telegram_markdown


def detect_ops_anomalies(
    ga4_ops: dict[str, Any] | None = None,
    reminders_scan: dict[str, Any] | None = None,
) -> list[dict[str, str]]:
    """Return prioritized list of anomalies: [{'severity': 'P0'|'P1', 'code': ..., 'message': ..., 'action': ...}]."""
    alerts: list[dict[str, str]] = []
    data = ga4_ops if isinstance(ga4_ops, dict) else {}

    # 1 & 2 & 6. Overview checks (traffic, engagement, revenue)
    ov = (data.get("overview") or {}).get("summary") or {}
    sess = ov.get("sessions") or {}
    sess_curr = float(sess.get("current") or 0)
    sess_prev = float(sess.get("previous") or 0)
    sess_delta = sess.get("delta_pct")
    if sess_prev >= 100 and sess_delta is not None:
        if sess_delta <= -25.0:
            alerts.append({
                "severity": "P0",
                "code": "traffic_drop",
                "message": f"GA4 7 天会话大幅下滑 {sess_delta:.1f}%（{int(sess_prev):,} → {int(sess_curr):,}）",
                "action": "先查 Google 算法窗口与 GSC 按词/按国拆解，确认是否排名或需求下滑",
            })
        elif sess_delta <= -15.0:
            alerts.append({
                "severity": "P1",
                "code": "traffic_drop",
                "message": f"GA4 7 天会话下滑 {sess_delta:.1f}%（{int(sess_prev):,} → {int(sess_curr):,}）",
                "action": "核对 GSC 核心落地页与国家维度变化",
            })

    eng = ov.get("engagementRate_pct") or {}
    eng_curr = eng.get("current")
    eng_prev = eng.get("previous")
    eng_dpp = eng.get("delta_pp")
    if sess_curr >= 100 and eng_dpp is not None:
        if eng_dpp <= -8.0:
            alerts.append({
                "severity": "P0",
                "code": "engagement_drop",
                "message": f"全站互动率骤降 {eng_dpp:+.2f}pp（{eng_prev}% → {eng_curr}%）",
                "action": "排查首屏加载异常、功能报错或近期引入的低匹配流量页",
            })
        elif eng_dpp <= -5.0:
            alerts.append({
                "severity": "P1",
                "code": "engagement_drop",
                "message": f"全站互动率下降 {eng_dpp:+.2f}pp（{eng_prev}% → {eng_curr}%）",
                "action": "按落地页与设备拆解定位互动拉低来源",
            })

    rev = ov.get("totalRevenue") or {}
    rev_curr = float(rev.get("current") or 0)
    rev_prev = float(rev.get("previous") or 0)
    rev_delta = rev.get("delta_pct")
    if rev_prev >= 10.0 and rev_delta is not None:
        if rev_delta <= -25.0:
            alerts.append({
                "severity": "P0",
                "code": "revenue_drop",
                "message": f"GA4 7 天收入大跌 {rev_delta:.1f}%（${rev_prev:.2f} → ${rev_curr:.2f}）",
                "action": "立刻排查广告位/支付回调/核心转化页异常",
            })
        elif rev_delta <= -15.0:
            alerts.append({
                "severity": "P1",
                "code": "revenue_drop",
                "message": f"GA4 7 天收入下滑 {rev_delta:.1f}%（${rev_prev:.2f} → ${rev_curr:.2f}）",
                "action": "结合 RPM/付费漏斗排查收入下滑原因",
            })

    # 3. Device engagement gap (Desktop vs Mobile)
    dev_rows = (data.get("by_device") or {}).get("rows") or []
    by_dev = {str(r.get("deviceCategory", "")).lower(): r for r in dev_rows}
    desk = by_dev.get("desktop")
    mob = by_dev.get("mobile")
    if desk and mob:
        d_sess = float(desk.get("sessions") or 0)
        m_sess = float(mob.get("sessions") or 0)
        d_eng = float(desk.get("engagementRate_pct") or 0)
        m_eng = float(mob.get("engagementRate_pct") or 0)
        gap = d_eng - m_eng
        if d_sess >= 100 and m_sess >= 100 and abs(gap) >= 8.0:
            weaker = "移动端" if gap > 0 else "桌面端"
            alerts.append({
                "severity": "P1",
                "code": "device_gap",
                "message": f"{weaker}互动率明显落后（桌面 {d_eng:.1f}% vs 移动 {m_eng:.1f}%，差 {abs(gap):.1f}pp）",
                "action": f"用本地 AI + Clarity 重点排查{weaker}交互体验与首屏遮挡",
            })

    # 4. Funnel steep drop-off (check every consecutive transition; report worst one)
    f_steps = (data.get("funnel") or {}).get("steps") or []
    worst_funnel_alert: dict[str, Any] | None = None
    for i in range(1, len(f_steps)):
        prev_s = f_steps[i - 1]
        curr_s = f_steps[i]
        prev_u = int(prev_s.get("users") or 0)
        curr_u = int(curr_s.get("users") or 0)
        drop_pct = float(curr_s.get("drop_pct") or 0)
        sev = None
        if prev_u >= 10 and drop_pct >= 80.0:
            sev = "P0"
        elif prev_u >= 50 and drop_pct >= 60.0:
            sev = "P1"
        if sev:
            rank = (0 if sev == "P0" else 1, -drop_pct)
            if worst_funnel_alert is None or rank < worst_funnel_alert["rank"]:
                worst_funnel_alert = {
                    "rank": rank,
                    "alert": {
                        "severity": sev,
                        "code": "funnel_steep_drop",
                        "message": (
                            f"漏斗断层：`{prev_s['event']}`({prev_u:,}) → `{curr_s['event']}`({curr_u:,}) "
                            f"流失 {drop_pct:.1f}%"
                        ),
                        "action": f"优先排查 `{prev_s['event']}` 到 `{curr_s['event']}` 的阻断卡点或缺失埋点",
                    },
                }
    if worst_funnel_alert:
        alerts.append(worst_funnel_alert["alert"])

    # 5. Low cross-promo CTR
    p_steps = (data.get("promo_funnel") or {}).get("steps") or []
    if len(p_steps) >= 2:
        imp_u = int(p_steps[0].get("users") or 0)
        clk_u = int(p_steps[1].get("users") or 0)
        ctr = float(p_steps[1].get("step_conv_pct") or 0)
        if imp_u >= 300 and ctr < 0.30:
            alerts.append({
                "severity": "P1",
                "code": "promo_low_ctr",
                "message": f"站内互推 CTR 偏低：{imp_u:,} 人曝光仅 {clk_u:,} 人点击（{ctr:.2f}%）",
                "action": "按落地页拆解互推表现，撤掉低效顶部条，聚焦高停留结果页卡片",
            })

    # 7. Due / overdue ops-log review checkpoints
    due_items = (reminders_scan or {}).get("due") or []
    if due_items:
        oldest = due_items[0]
        alerts.append({
            "severity": "P0",
            "code": "overdue_review",
            "message": f"有 {len(due_items)} 条复盘检查点已到期（最早 `{oldest['review_date']}`）",
            "action": "在本地用 site-daily-ops 核验数据并回填统一台账 ✅/❌/➖ 结论",
        })

    # 8 & 9. AdSense monetization efficiency rules (silent when no ad data)
    ad = data.get("ad_monetization")
    if isinstance(ad, dict) and ad.get("has_ad_data"):
        ad_sum = ad.get("summary") or {}
        tot_imp = int(ad_sum.get("publisherAdImpressions") or 0)
        site_ecpm = float(ad_sum.get("ecpm") or 0.0)
        if tot_imp >= 500 and site_ecpm > 0:
            by_unit = ad.get("by_unit") or []
            weak_units = []
            for u in by_unit:
                uname = str(u.get("adUnitName") or "")
                if not uname or uname == "(not set)":
                    continue
                u_imp = int(u.get("publisherAdImpressions") or 0)
                u_ecpm = float(u.get("ecpm") or 0.0)
                imp_share = u_imp / tot_imp
                if u_imp >= 200 and imp_share >= 0.25 and u_ecpm < site_ecpm * 0.5:
                    weak_units.append((imp_share, uname, u_imp, float(u.get("totalAdRevenue") or 0.0), u_ecpm))
            if weak_units:
                weak_units.sort(reverse=True)
                share, uname, u_imp, u_rev, u_ecpm = weak_units[0]
                alerts.append({
                    "severity": "P1",
                    "code": "low_ecpm_unit",
                    "message": (
                        f"低效广告位 `{uname}` 占 {share * 100:.1f}% 展示（{u_imp:,} 次）"
                        f"但 eCPM 仅 ${u_ecpm:.2f}（全站均值 ${site_ecpm:.2f}，收入 ${u_rev:.2f}）"
                    ),
                    "action": "检查 Active View 可见率；考虑下线/上移该低效位或测激励广告替代",
                })

        top_c = ad.get("top_country_detail") or {}
        tc_name = str(top_c.get("country") or "")
        tc_sess = int(top_c.get("sessions") or 0)
        if tc_name and tc_sess >= 200:
            for os_row in top_c.get("by_os") or []:
                os_name = str(os_row.get("operatingSystem") or "")
                if not os_name or os_name == "(not set)":
                    continue
                o_sess = int(os_row.get("sessions") or 0)
                o_imp_s = float(os_row.get("imp_per_session") or 0.0)
                o_srpm = float(os_row.get("session_rpm") or 0.0)
                share = o_sess / tc_sess
                if o_sess >= 100 and share >= 0.20 and o_imp_s < 0.8:
                    alerts.append({
                        "severity": "P1",
                        "code": "low_fill_os",
                        "message": (
                            f"{tc_name} 的 `{os_name}` 占 {share * 100:.1f}% 会话（{o_sess:,}）"
                            f"但展示/会话仅 {o_imp_s:.2f}（sRPM ${o_srpm:.2f}）"
                        ),
                        "action": "疑似校园本/广告拦截人群稀释，评估周中 vs 周末趋势与激励变现",
                    })
                    break

    alerts.sort(key=lambda a: 0 if a["severity"] == "P0" else 1)
    return alerts


def format_telegram_anomalies(alerts: list[dict[str, str]], max_items: int = 5) -> str:
    """Render compact Telegram-safe anomaly red-flag block."""
    if not alerts:
        return ""
    lines = ["─────────────────────", "🚨 *本周异常标红（建议叫本地 AI 介入）*"]
    for a in alerts[:max_items]:
        icon = "🔴" if a["severity"] == "P0" else "🟡"
        msg = escape_telegram_markdown(a["message"])
        lines.append(f"{icon} {msg}")
    return "\n".join(lines)


def format_markdown_anomalies(alerts: list[dict[str, str]], section_num: str | None = None) -> str:
    """Render Markdown anomaly priority table for weekly report attachment."""
    if not alerts:
        return ""
    heading = f"## {section_num}. 🚨 本周异常标红（优先诊断清单）" if section_num else "## 🚨 本周异常标红（优先诊断清单）"
    lines = [
        heading,
        "",
        "| 级别 | 异常信号 | 建议动作 |",
        "|---|---|---|",
    ]
    for a in alerts:
        badge = "🔴 P0" if a["severity"] == "P0" else "🟡 P1"
        safe_msg = a["message"].replace("|", "\\|")
        safe_act = a["action"].replace("|", "\\|")
        lines.append(f"| {badge} | {safe_msg} | {safe_act} |")
    lines.append("")
    return "\n".join(lines)
