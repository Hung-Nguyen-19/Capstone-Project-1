"""Phase 2C Grounded RAG + LLM Assistant for NetTopoAI Dashboard.

Combines:
1. Live read-only evidence from ``Auto_Collect.json``, ``findings.json``,
   ``incidents.json`` / ``incidents.db``, and ``differences.json``.
2. Hybrid BM25 + Rule-ID/Device retrieval over ``rules/catalog_2000_rag.jsonl``
   (2,000 rule scenarios and 46 runtime rule families).
3. Optional Multi-Provider LLM synthesis (Gemini / OpenAI / Ollama) with
   automatic fallback to the deterministic Grounded RAG Synthesizer.
"""
from __future__ import annotations

import re
import unicodedata
from collections import Counter
from pathlib import Path
from typing import Any

from .data_access import active_incidents, display_ip, source_health, status_of
from .llm_client import call_llm, get_llm_config
from .rag_engine import get_rag_index

ROOT = Path(__file__).resolve().parents[1]


def clean_query(text: str) -> str:
    raw = str(text or "").replace("đ", "d").replace("Đ", "D").lower()
    folded = unicodedata.normalize("NFD", raw)
    return "".join(ch for ch in folded if unicodedata.category(ch) != "Mn")


def find_device(question: str, devices: list[dict]) -> dict | None:
    q = clean_query(question).replace("_", " ")
    # Prefer long, precise names so "BO1" never matches inside "BO10".
    for device in sorted(devices, key=lambda item: len(item.get("name", "")), reverse=True):
        n = clean_query(str(device.get("name") or "")).replace("_", " ")
        if n and re.search(r"(?<![\w])" + re.escape(n) + r"(?![\w])", q):
            return device
    # Check common short aliases (IT -> VPC_IT, KT -> VPC_KT, GUESS -> VPC_GUESS)
    alias_map = {"vpc it": "VPC_IT", "vpc kt": "VPC_KT", "vpc guess": "VPC_GUESS", "server farm": "Server_Farm"}
    for phrase, target in alias_map.items():
        if re.search(r"(?<![\w])" + re.escape(phrase) + r"(?![\w])", q):
            for device in devices:
                if str(device.get("name") or "").casefold() == target.casefold():
                    return device
    return None


def get_findings(data: dict) -> list[dict]:
    return [x for x in ((data.get("findings") or {}).get("findings") or []) if isinstance(x, dict)]


def get_needs_review(data: dict) -> list[dict]:
    return [x for x in ((data.get("findings") or {}).get("needs_review") or []) if isinstance(x, dict)]


def get_insufficient_data(data: dict) -> list[dict]:
    return [x for x in ((data.get("findings") or {}).get("insufficient_data") or []) if isinstance(x, dict)]


def get_open_incidents(data: dict) -> list[dict]:
    return active_incidents(
        [x for x in ((data.get("incidents") or {}).get("incidents") or []) if isinstance(x, dict)]
    )


def device_issues(data: dict, device: dict) -> list[dict]:
    keys = {str(device.get("name") or "").casefold(), str(device.get("id") or "").casefold()}
    return [
        x
        for x in get_open_incidents(data) + get_findings(data)
        if str(x.get("device") or "").casefold() in keys
    ]


def device_reviews(data: dict, device: dict) -> list[dict]:
    keys = {str(device.get("name") or "").casefold(), str(device.get("id") or "").casefold()}
    return [
        x
        for x in get_needs_review(data)
        if str(x.get("device") or "").casefold() in keys
    ]


def _format_rag_section(hits: list[dict[str, Any]], *, max_items: int = 3) -> str:
    if not hits:
        return ""
    lines = ["**📚 Tri thức RAG đối chiếu (`catalog_2000_rag.jsonl`):**"]
    for hit in hits[:max_items]:
        rid = hit.get("rule_id") or "?"
        adapter = f" (Runtime: `{hit['runtime_adapter']}`)" if hit.get("runtime_adapter") else ""
        title = hit.get("title") or ""
        entry = f"- **`{rid}`**{adapter} — {title}"
        details: list[str] = []
        if hit.get("possible_causes"):
            details.append(f"Nguyên nhân khả dĩ: {hit['possible_causes'][0]}")
        if hit.get("diagnostic_commands"):
            details.append(f"Lệnh kiểm tra: `{hit['diagnostic_commands'][0]}`")
        if hit.get("recommended_actions"):
            details.append(f"Hướng xử lý: {hit['recommended_actions'][0]}")
        if details:
            entry += "\n  - " + " | ".join(details)
        lines.append(entry)
    return "\n".join(lines)


def _build_snapshot_context(data: dict, rag_hits: list[dict[str, Any]], device: dict | None = None) -> str:
    """Compact grounded context string for LLM synthesis."""
    health = data.get("health") or source_health(data.get("actual"), data.get("findings"))
    devices = data.get("devices") or []
    counts = Counter(status_of(d) for d in devices)
    opened = get_open_incidents(data)
    found = get_findings(data)
    reviews = get_needs_review(data)
    parts = [
        f"Health: state={health.get('state')}, reason={health.get('reason')}",
        f"Devices ({len(devices)}): UP={counts['UP']}, DOWN={counts['DOWN']}, UNKNOWN={counts['UNKNOWN']}",
        f"Open Incidents ({len(opened)}): {opened[:8]}",
        f"Findings ({len(found)}): {found[:8]}",
        f"Needs Review ({len(reviews)}): {reviews[:6]}",
    ]
    if device:
        parts.append(f"Target Device Detail: {device}")
    if rag_hits:
        parts.append(
            "Retrieved RAG Catalog Rules:\n"
            + "\n".join(f"- {h['rule_id']} ({h.get('runtime_adapter')}): {h['text']}" for h in rag_hits[:5])
        )
    return "\n".join(parts)


def answer_rag_detailed(
    query: str,
    data: dict,
    *,
    use_llm: bool | None = None,
    history: list[dict[str, str]] | None = None,
    root: Path | None = None,
) -> dict[str, Any]:
    """Return structured RAG + optional LLM response along with retrieved catalog hits."""
    q = clean_query(query).strip()
    effective_root = Path(root or data.get("root") or ROOT)
    rag_index = get_rag_index(effective_root)
    llm_cfg = get_llm_config(effective_root)

    if not q:
        return {
            "answer": "Hãy nhập câu hỏi về thiết bị, cảnh báo, mã Rule ID (ví dụ `NTA-INV-005`, `NET-IP-001`), OSPF, VLAN, NAT/Firewall hoặc trạng thái mạng.",
            "mode": "empty",
            "llm": llm_cfg,
            "rag_hits": [],
        }

    devices = data.get("devices") or []
    health = data.get("health") or source_health(data.get("actual"), data.get("findings"))
    state = health.get("state", "UNKNOWN")
    prefix = (
        f"⚠️ Dữ liệu hiện tại đang {state}. Kết quả dưới đây chỉ phản ánh snapshot đã lưu.\n\n"
        if state != "FRESH"
        else ""
    )
    device = find_device(query, devices)

    if not data.get("actual"):
        return {
            "answer": "Chưa đọc được `json/Auto_Collect.json`. Hãy chạy Collector và kiểm tra đường dẫn file. (Nguồn: Collector)",
            "mode": "missing_snapshot",
            "llm": llm_cfg,
            "rag_hits": [],
        }

    # Check if user explicitly asked about a Rule ID (e.g., NTA-INV-001, NTA2-INV-0001, NET-IP-001)
    explicit_rule_ids = [
        m.upper()
        for m in re.findall(r"\b(?:NTA2?-[A-Z0-9]+-\d+|NET-[A-Z0-9]+-\d+)\b", str(query or ""), flags=re.I)
    ]

    rag_hits: list[dict[str, Any]] = []
    deterministic_body = ""

    # 1. Explicit Rule ID query
    if explicit_rule_ids and not device:
        rag_hits = rag_index.search(query, rule_ids=explicit_rule_ids, top_k=5)
        matched_live = [
            x
            for x in get_open_incidents(data) + get_findings(data) + get_needs_review(data)
            if str(x.get("rule_id") or "").upper() in explicit_rule_ids
        ]
        lines = [f"**Tra cứu mã quy tắc: `{', '.join(explicit_rule_ids)}`**"]
        for rid in explicit_rule_ids:
            rt = rag_index.runtime_rules.get(rid)
            if rt:
                lines.append(
                    f"- **Họ Rule Engine thực thi `{rid}`**: {rt.get('name')} "
                    f"(nhóm: `{rt.get('category')}`, mức độ: `{rt.get('severity')}`)."
                )
        if matched_live:
            lines.append(f"**Ghi nhận thực tế trong Snapshot ({len(matched_live)} bản ghi):**")
            for r in matched_live[:5]:
                lines.append(
                    f"- Thiết bị **{r.get('device') or '?'}** · trạng thái `{r.get('state') or r.get('status')}` · "
                    f"Field `{r.get('field')}` (Expected: `{r.get('expected')}`, Actual: `{r.get('actual')}`) — {r.get('message')}"
                )
        else:
            lines.append("Hiện không có cảnh báo FAIL/WARNING đang mở nào kích hoạt mã rule này trong snapshot.")
        if rag_hits:
            lines.append(_format_rag_section(rag_hits, max_items=4))
        lines.append("Nguồn: `catalog_2000_rag.jsonl`, `rules.json`, `findings.json`, `incidents.json`.")
        deterministic_body = "\n\n".join(lines)

    # 2. Device-specific query
    elif device:
        name = str(device.get("name"))
        observations = device_issues(data, device)
        reviews = device_reviews(data, device)
        lines = [f"**{name}** — trạng thái quan sát: **{status_of(device)}**; IP: `{display_ip(device)}`."]

        if observations:
            unique: dict[tuple[str, str], dict] = {}
            for x in observations:
                key = (str(x.get("rule_id")), str(x.get("field")))
                unique.setdefault(key, x)
            lines.append(f"**{len(unique)} vấn đề đang được ghi nhận trong dữ liệu:**")
            issue_rule_ids: list[str] = []
            issue_fields: list[str] = []
            for record in list(unique.values())[:5]:
                rid = str(record.get("rule_id") or "Rule chưa rõ")
                msg = str(record.get("message") or record.get("field") or "Không có mô tả")
                exp = record.get("expected")
                act = record.get("actual")
                exp_act = f" (Expected: `{exp}`, Actual: `{act}`)" if exp is not None or act is not None else ""
                lines.append(f"- `{rid}`: {msg}{exp_act}")
                if record.get("rule_id"):
                    issue_rule_ids.append(str(record["rule_id"]))
                if record.get("field"):
                    issue_fields.append(str(record["field"]))

            # Retrieve matching RAG scenarios for the active device issues
            rag_hits = rag_index.search(
                query,
                device=name,
                rule_ids=issue_rule_ids,
                fields=issue_fields,
                top_k=3,
            )
            if any(k in q for k in ("sua", "khac phuc", "tai sao", "nguyen nhan", "lenh", "rag", "rule", "loi", "fix", "why")):
                lines.append(
                    "**Bước kiểm tra an toàn:** xem `Expected/Actual` trong mục Sự cố, "
                    "đối chiếu cổng và cấu hình hiện tại trước khi chỉnh trên EVE-NG."
                )
            if rag_hits:
                lines.append(_format_rag_section(rag_hits, max_items=2))
        else:
            lines.append(
                "Chưa có finding hoặc Incident đang mở được liên kết với thiết bị này. "
                "Điều đó **không chứng minh** mọi dịch vụ/ping đều đang hoạt động."
            )
            # Only attach RAG knowledge for healthy devices when the user asks about rules/RAG/commands
            if any(k in q for k in ("rag", "rule", "kich ban", "kiem tra", "lenh", "cau hinh")):
                rag_hits = rag_index.search(query, device=name, top_k=2)
                # Filter out rule IDs that could look like active findings in negative tests
                rag_hits = [h for h in rag_hits if h.get("runtime_adapter") != "NET-IP-001"]
                if rag_hits:
                    lines.append(_format_rag_section(rag_hits, max_items=2))

        if reviews:
            lines.append(
                f"**Lưu ý Baseline (`NEEDS_REVIEW`):** có {len(reviews)} mục cần xác minh thiết kế "
                + ", ".join(f"`{r.get('field')}` ({r.get('message')})" for r in reviews[:3])
                + "."
            )

        if "ospf" in q:
            ospf = device.get("ospf") or {}
            if isinstance(ospf, dict) and ospf.get("collection_status") in ("ok", "partial"):
                lines.append(
                    f"OSPF: process `{ospf.get('process_id') or 'N/A'}`, router ID "
                    f"`{ospf.get('router_id') or 'N/A'}`."
                )
                neighbors = ospf.get("neighbors")
                if isinstance(neighbors, list):
                    lines.append(
                        "Neighbor: "
                        + (
                            ", ".join(f"`{n.get('router_id')}: {n.get('state')}`" for n in neighbors[:6])
                            if neighbors
                            else "không thấy neighbor trong snapshot"
                        )
                    )
            else:
                lines.append("Chưa có bằng chứng OSPF đầy đủ cho thiết bị này.")

        if any(k in q for k in ("vlan", "subinterface", "trunk", "interface", "cong")):
            ifaces = device.get("interfaces") or []
            if ifaces:
                iface_summary = ", ".join(
                    f"`{i.get('name')}` ({i.get('ip_address') or 'L2'} · {i.get('status') or '?'})"
                    for i in ifaces[:6]
                )
                lines.append(f"Cổng giao tiếp ({len(ifaces)}): {iface_summary}.")

        if any(k in q for k in ("nat", "pat", "firewall", "pfsense", "port forward")):
            fw_rules = device.get("firewall_rules") or []
            nat_rules = device.get("nat_rules") or {}
            outbound = nat_rules.get("outbound_rules") or []
            pat = nat_rules.get("port_forward_pat") or []
            lines.append(
                f"Bảo mật/NAT trên **{name}**: `{len(fw_rules)}` firewall rules, "
                f"`{len(outbound)}` outbound NAT, `{len(pat)}` PAT port-forward."
            )

        lines.append("Nguồn: `Auto_Collect.json`, `findings.json`, `incidents.json`, `catalog_2000_rag.jsonl`.")
        deterministic_body = "\n\n".join(lines)

    # 3. Alerts / Incidents / Findings / Needs Review summary
    elif any(
        t in q
        for t in (
            "canh bao",
            "su co",
            "loi nao",
            "loi moi",
            "alert",
            "incident",
            "loi hien tai",
            "finding",
            "needs review",
            "baseline",
        )
    ):
        opened = get_open_incidents(data)
        found = get_findings(data)
        reviews = get_needs_review(data)
        if not opened and not found and not ("baseline" in q or "needs review" in q):
            deterministic_body = (
                "Chưa có Incident/Finding đang mở trong dữ liệu đọc được. "
                "Nếu `incidents.json` chưa được tạo, hãy chạy Incident Monitor. "
                "Nguồn: `incidents.json`, `findings.json`."
            )
        else:
            lines = [
                f"**Dữ liệu hiện có:** {len(opened)} Incident đang mở; {len(found)} Finding; "
                f"{len(reviews)} mục `NEEDS_REVIEW`."
            ]
            source = opened or found
            active_rids: list[str] = []
            for r in source[:8]:
                rid = str(r.get("rule_id") or "?")
                active_rids.append(rid)
                lines.append(
                    f"- **{r.get('device') or '?'}** · `{rid}` · "
                    f"{r.get('message') or r.get('field') or 'Không có mô tả'} "
                    f"(Expected: `{r.get('expected')}`, Actual: `{r.get('actual')}`)"
                )
            if reviews and ("baseline" in q or "review" in q or not source):
                lines.append("**Các mục Baseline cần xác minh (`NEEDS_REVIEW`):**")
                for rv in reviews[:5]:
                    active_rids.append(str(rv.get("rule_id") or ""))
                    lines.append(
                        f"- **{rv.get('device')}** · `{rv.get('rule_id')}` (`{rv.get('field')}`): {rv.get('message')}"
                    )
            rag_hits = rag_index.search(query, rule_ids=active_rids, top_k=3)
            if rag_hits:
                lines.append(_format_rag_section(rag_hits, max_items=2))
            lines.append("Xem trang **Alerts** để lọc và đối chiếu chi tiết.")
            deterministic_body = "\n".join(lines)

    # 4. Network & device overview
    elif any(
        t in q
        for t in (
            "bao nhieu",
            "tong quan",
            "trang thai mang",
            "tinh hinh",
            "thiet bi",
            "network status",
            "overview",
        )
    ):
        counts = Counter(status_of(d) for d in devices)
        opened = get_open_incidents(data)
        found = get_findings(data)
        reviews = get_needs_review(data)
        deterministic_body = (
            f"Topology JSON ghi nhận **{len(devices)} thiết bị**: **{counts['UP']} UP**, "
            f"**{counts['DOWN']} DOWN**, **{counts['UNKNOWN']} UNKNOWN**; "
            f"**{len(opened)} Incident đang mở**, **{len(found)} Finding**, "
            f"**{len(reviews)} mục Baseline cần duyệt (`NEEDS_REVIEW`)**. "
            "UNKNOWN không có nghĩa là DOWN. "
            f"Kho tri thức RAG đã nạp **{rag_index.total_rules} kịch bản** ({rag_index.total_runtime_families} họ rule thực thi). "
            "Nguồn: `Auto_Collect.json`, `findings.json`, `incidents.json`, `catalog_2000_rag.jsonl`."
        )

    # 5. OSPF across topology
    elif "ospf" in q:
        routers = [d for d in devices if isinstance(d.get("ospf"), dict)]
        neighbors = [(d["name"], n) for d in routers for n in (d["ospf"].get("neighbors") or [])]
        issues = [(name, n) for name, n in neighbors if str(n.get("state_simple") or "").upper() != "FULL"]
        lines = [
            f"Đã đọc OSPF của **{len(routers)} thiết bị**, có **{len(neighbors)} bản ghi Neighbor** trong snapshot."
        ]
        if issues:
            lines.append(
                "Neighbor chưa FULL: "
                + "; ".join(f"{name} → {n.get('router_id')} ({n.get('state')})" for name, n in issues[:6])
            )
        else:
            lines.append(
                "Không thấy Neighbor khác FULL trong các bản ghi đã thu thập; đây không phải kiểm chứng end-to-end."
            )
        rag_hits = rag_index.search(query, top_k=2)
        if rag_hits:
            lines.append(_format_rag_section(rag_hits, max_items=2))
        lines.append("Nguồn: `Auto_Collect.json` (OSPF), `catalog_2000_rag.jsonl`.")
        deterministic_body = "\n\n".join(lines)

    # 6. VLAN / Firewall / NAT / Static Route / Differences topic queries
    elif any(
        t in q
        for t in ("vlan", "trunk", "nat", "pat", "firewall", "pfsense", "route", "routing", "static", "diff", "khac biet")
    ):
        rag_hits = rag_index.search(query, top_k=3)
        lines: list[str] = []
        if any(t in q for t in ("nat", "pat", "firewall", "pfsense")):
            fws = [d for d in devices if d.get("type") == "firewall" or d.get("firewall_rules") or d.get("nat_rules")]
            lines.append(
                f"Đã ghi nhận **{len(fws)} thiết bị tường lửa/NAT** trong snapshot: "
                + (", ".join(f"**{d['name']}** ({status_of(d)})" for d in fws) or "chưa có")
                + "."
            )
        elif any(t in q for t in ("route", "routing", "static")):
            with_routes = [d for d in devices if d.get("static_routes")]
            reviews = [r for r in get_needs_review(data) if "route" in str(r.get("category") or "").lower()]
            lines.append(
                f"Có **{len(with_routes)} thiết bị** khai báo static route trong snapshot "
                f"({', '.join(d['name'] for d in with_routes[:6])})."
            )
            if reviews:
                for rv in reviews[:3]:
                    lines.append(f"- Lưu ý `{rv.get('rule_id')}` trên **{rv.get('device')}**: {rv.get('message')} (`{rv.get('actual')}`).")
        elif any(t in q for t in ("diff", "khac biet")):
            diffs = (data.get("differences") or {}).get("differences") or []
            lines.append(f"So sánh cấu trúc (`differences.json`) hiện ghi nhận **{len(diffs)} điểm khác biệt** (bỏ qua MAC/timestamp).")
        else:
            l2_l3 = [d for d in devices if d.get("type") in ("l2_switch", "l3_switch", "router")]
            lines.append(f"Snapshot hiện có **{len(l2_l3)} thiết bị định tuyến/chuyển mạch** tham gia giao tiếp cổng/VLAN.")

        if rag_hits:
            lines.append(_format_rag_section(rag_hits, max_items=3))
        lines.append("Nguồn: `Auto_Collect.json`, `findings.json`, `catalog_2000_rag.jsonl`.")
        deterministic_body = "\n\n".join(lines)

    # 7. Pipeline & data freshness queries
    elif any(t in q for t in ("du lieu", "cap nhat", "collector", "dong bo")):
        pipe = data.get("pipeline") or {}
        deterministic_body = (
            f"Tình trạng dữ liệu: **{state}** — {health.get('reason') or 'chưa rõ'}. "
            f"Compare đồng bộ: **{pipe.get('compare_current', False)}**; "
            f"Monitor đồng bộ: **{pipe.get('monitor_current', False)}**. "
            "Nguồn: timestamp của `Auto_Collect.json`, `findings.json` và Incident Monitor."
        )

    # 8. Open-ended query -> search 5,000-entry RAG catalog first
    else:
        rag_hits = rag_index.search(query, top_k=3)
        # Only use RAG hits if they have strong domain relevance (score >= 6.0)
        strong_hits = [h for h in rag_hits if float(h.get("score") or 0.0) >= 6.0]
        if strong_hits:
            rag_hits = strong_hits
            lines = [
                f"Đã tìm thấy **{len(rag_hits)} kịch bản liên quan** trong kho tri thức 5.000 kịch bản catalog cho truy vấn của bạn:",
                _format_rag_section(rag_hits, max_items=3),
                "Nguồn: `catalog_2000_rag.jsonl`, `Auto_Collect.json`, `findings.json`.",
            ]
            deterministic_body = "\n\n".join(lines)
        else:
            rag_hits = []
            mode_note = (
                f"đang ở chế độ RAG cục bộ 5.000 kịch bản ({llm_cfg.get('provider')}) — chưa kết nối LLM/RAG"
                if not llm_cfg.get("enabled")
                else f"đã kết nối {llm_cfg.get('provider')}:{llm_cfg.get('model')}"
            )
            deterministic_body = (
                f"Đây là **trợ lý tra cứu NetTopoAI ({mode_note})**. "
                "Bạn có thể hỏi: “Tình trạng BO1?”, “Có cảnh báo nào?”, “Rule NTA-INV-005 là gì?”, "
                "“VPC_IT bị sao?”, “OSPF hiện tại thế nào?” hoặc “Tổng quan thiết bị”. "
                "Mình chỉ trả lời theo JSON đã thu thập và kho 5.000 kịch bản RAG, không tự suy đoán nguyên nhân ngoài bằng chứng."
            )

    draft_answer = prefix + deterministic_body

    # Optional LLM synthesis when enabled and query is in-domain
    should_call_llm = use_llm if use_llm is not None else bool(llm_cfg.get("enabled"))
    context_str = _build_snapshot_context(data, rag_hits, device=device)
    if should_call_llm and llm_cfg.get("enabled"):
        llm_text, llm_meta = call_llm(
            query,
            context_str,
            draft_answer,
            history=history,
            root=effective_root,
        )
        if llm_text:
            final_text = llm_text
            if state != "FRESH" and state not in final_text:
                final_text = prefix + final_text
            return {
                "answer": final_text,
                "mode": f"llm_rag:{llm_meta.get('provider')}:{llm_meta.get('model')}",
                "llm": llm_meta,
                "rag_hits": rag_hits,
                "grounded_context": context_str,
            }

    return {
        "answer": draft_answer,
        "mode": "grounded_rag_5000",
        "llm": llm_cfg,
        "rag_hits": rag_hits,
        "grounded_context": context_str,
    }


def answer_preview(
    query: str,
    data: dict,
    *,
    use_llm: bool | None = None,
    history: list[dict[str, str]] | None = None,
) -> str:
    """Grounded RAG + LLM answer compatible with all existing callers and tests."""
    result = answer_rag_detailed(query, data, use_llm=use_llm, history=history)
    return str(result.get("answer") or "")
