"""RAG (Retrieval-Augmented Generation) engine over NetTopoAI's 5,000-entry catalog.

Indexes ``rules/catalog_2000_rag.jsonl`` (and optional structured metadata from
``rules/catalog_2000.json`` and ``rules/rules.json``) using a zero-dependency,
Vietnamese-aware hybrid BM25 + exact-match retriever (Rule ID, Runtime Adapter,
Device, Category, and Topic).
"""
from __future__ import annotations

import json
import math
import re
import unicodedata
from collections import Counter
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]

STOPWORDS = {
    "la", "va", "cua", "co", "khong", "trong", "tren", "cho", "voi", "cac",
    "mot", "nhung", "duoc", "bi", "tai", "sao", "the", "nao", "gi", "khi",
    "neu", "thi", "hay", "hoac", "den", "tu", "da", "dang", "se", "can",
    "kiem", "tra", "xem", "hoi", "ve", "ban", "toi", "minh", "biet", "ai",
    "xin", "chao", "giup", "nhu", "nay", "do", "o", "ra", "vao", "len",
    "what", "is", "the", "of", "in", "on", "to", "for", "and", "or", "are",
    "there", "any", "how", "why", "who", "you",
}

TOPIC_CATEGORY_BOOSTS: dict[str, set[str]] = {
    "ospf": {"OSPF", "OSX"},
    "neighbor": {"OSPF", "OSX"},
    "adjacency": {"OSPF", "OSX"},
    "area": {"OSPF", "OSX"},
    "vlan": {"VLAN", "VLX"},
    "trunk": {"VLAN", "VLX", "IFX"},
    "access": {"VLAN", "VLX", "IFX"},
    "nat": {"NAT", "NTX", "PFX"},
    "pat": {"NAT", "NTX", "PFX"},
    "port forward": {"NAT", "NTX", "PFX"},
    "outbound": {"NAT", "NTX"},
    "firewall": {"FW", "PFX"},
    "pfsense": {"FW", "PFX", "NAT", "NTX"},
    "acl": {"FW", "PFX"},
    "route": {"RTE", "RTX", "PATH"},
    "routing": {"RTE", "RTX", "PATH", "OSPF", "OSX"},
    "static": {"RTE", "RTX"},
    "default": {"RTE", "RTX"},
    "next hop": {"RTE", "RTX"},
    "ip": {"IP", "IPX", "HOST", "HST"},
    "subnet": {"IP", "IPX", "HOST", "HST"},
    "gateway": {"IP", "IPX", "HOST", "HST"},
    "duplicate": {"IP", "IPX", "OSPF", "OSX"},
    "interface": {"INF", "IFX", "LNK"},
    "cong": {"INF", "IFX", "LNK"},
    "day": {"LNK", "IFX"},
    "link": {"LNK", "IFX"},
    "ket noi": {"LNK", "IFX", "PATH", "OSPF", "OSX"},
    "down": {"INF", "IFX", "INV"},
    "shutdown": {"INF", "IFX"},
    "collector": {"DAT", "DATA"},
    "stale": {"DAT", "DATA"},
    "du lieu": {"DAT", "DATA"},
    "baseline": {"CHG", "DAT", "DATA", "INV"},
    "vpc": {"HOST", "HST", "IP", "IPX"},
    "server": {"HOST", "HST"},
}


def normalize_text(text: Any) -> str:
    """Lowercase and strip Vietnamese diacritics (including đ/Đ) for indexing."""
    raw = str(text or "").replace("đ", "d").replace("Đ", "D").lower()
    folded = unicodedata.normalize("NFD", raw)
    return "".join(ch for ch in folded if unicodedata.category(ch) != "Mn")


def tokenize(text: Any) -> list[str]:
    norm = normalize_text(text)
    tokens = re.findall(r"[a-z0-9_./-]+", norm)
    return [tok for tok in tokens if len(tok) > 1 and tok not in STOPWORDS]


def _extract_section(text: str, labels: tuple[str, ...]) -> list[str]:
    """Extract diagnostic commands, possible causes, or actions from RAG text."""
    for label in labels:
        pattern = rf"{re.escape(label)}\s*:\s*([^.]+(?:\.[^A-ZÀ-Ỹ][^.]*)*)"
        match = re.search(pattern, text, flags=re.IGNORECASE)
        if match:
            val = match.group(1).strip(" .")
            if val:
                return [val]
    return []


def _extract_devices_from_text(text: str) -> list[str]:
    match = re.search(r"Thiết bị\s*:\s*([^.|]+)", text)
    if not match:
        return []
    return [part.strip() for part in match.group(1).split(",") if part.strip()]


class CatalogRAGIndex:
    """In-memory BM25 + structured metadata index over the 5,000-entry catalog."""

    def __init__(self, root: Path = ROOT) -> None:
        self.root = Path(root)
        self.rules_dir = self.root / "rules"
        self.records: list[dict[str, Any]] = []
        self.by_rule_id: dict[str, dict[str, Any]] = {}
        self.by_adapter: dict[str, list[dict[str, Any]]] = {}
        self.runtime_rules: dict[str, dict[str, Any]] = {}
        self._doc_tokens: list[Counter[str]] = []
        self._doc_lens: list[int] = []
        self._avg_dl: float = 1.0
        self._df: Counter[str] = Counter()
        self._load()

    def _load(self) -> None:
        rag_jsonl = self.rules_dir / "catalog_2000_rag.jsonl"
        catalog_json = self.rules_dir / "catalog_2000.json"
        runtime_json = self.rules_dir / "rules.json"

        # 1. Load runtime rules (46 executable rule families)
        if runtime_json.is_file():
            try:
                doc = json.loads(runtime_json.read_text(encoding="utf-8-sig"))
                for r in doc.get("rules") or []:
                    if isinstance(r, dict) and r.get("id"):
                        self.runtime_rules[str(r["id"]).upper()] = r
            except (OSError, ValueError):
                pass

        # 2. Load optional structured catalog_2000.json for rich fields
        structured_by_id: dict[str, dict[str, Any]] = {}
        if catalog_json.is_file():
            try:
                doc = json.loads(catalog_json.read_text(encoding="utf-8-sig"))
                for item in doc.get("rules") or []:
                    if isinstance(item, dict) and item.get("rule_id"):
                        structured_by_id[str(item["rule_id"]).upper()] = item
            except (OSError, ValueError):
                pass

        # 3. Load primary RAG JSONL (5,000 lines)
        raw_records: list[dict[str, Any]] = []
        if rag_jsonl.is_file():
            try:
                with rag_jsonl.open("r", encoding="utf-8-sig") as f:
                    for line in f:
                        line = line.strip()
                        if not line:
                            continue
                        item = json.loads(line)
                        if isinstance(item, dict) and item.get("rule_id"):
                            raw_records.append(item)
            except (OSError, ValueError):
                pass

        # Fallback to catalog_2000.json if JSONL was missing
        if not raw_records and structured_by_id:
            for rule_id, item in structured_by_id.items():
                raw_records.append({
                    "rule_id": item.get("rule_id", rule_id),
                    "category": item.get("category", ""),
                    "title": item.get("title", ""),
                    "text": item.get("rag_text") or item.get("title", ""),
                    "readiness": item.get("readiness", ""),
                    "current_topology_scope": item.get("current_topology_scope", ""),
                    "runtime_adapter": item.get("runtime_adapter"),
                })

        for item in raw_records:
            rule_id = str(item.get("rule_id") or "").strip()
            rule_key = rule_id.upper()
            extra = structured_by_id.get(rule_key) or {}
            text = str(item.get("text") or extra.get("rag_text") or "")
            title = str(item.get("title") or extra.get("title") or "")
            category = str(item.get("category") or extra.get("category") or "").upper()
            adapter = item.get("runtime_adapter") or extra.get("runtime_adapter")
            adapter_str = str(adapter).strip().upper() if adapter else None

            devices = list(extra.get("applicable_devices") or [])
            if not devices:
                devices = _extract_devices_from_text(text)

            diag_cmds = list(extra.get("diagnostic_causes") or extra.get("diagnostic_commands") or [])
            if not diag_cmds:
                diag_cmds = _extract_section(text, ("Lệnh chẩn đoán", "Lệnh kiểm tra"))

            causes = list(extra.get("possible_causes") or [])
            if not causes:
                causes = _extract_section(text, ("Nguyên nhân khả dĩ", "Nguyên nhân có thể"))

            actions = list(extra.get("recommended_actions") or [])
            if not actions:
                actions = _extract_section(text, ("Hướng xử lý", "Xử lý"))

            subject = extra.get("subject") if isinstance(extra.get("subject"), dict) else {}

            record = {
                "rule_id": rule_id,
                "category": category,
                "category_name": str(extra.get("category_name") or category),
                "title": title,
                "text": text,
                "readiness": str(item.get("readiness") or extra.get("readiness") or ""),
                "scope": str(item.get("current_topology_scope") or extra.get("current_topology_scope") or ""),
                "runtime_adapter": adapter_str,
                "devices": devices,
                "devices_norm": {normalize_text(d).replace(" ", "_") for d in devices if d},
                "subject_path": str(subject.get("path") or ""),
                "subject_entity": str(subject.get("entity") or ""),
                "diagnostic_commands": diag_cmds,
                "possible_causes": causes,
                "recommended_actions": actions,
            }
            self.records.append(record)
            self.by_rule_id[rule_key] = record
            if adapter_str:
                self.by_adapter.setdefault(adapter_str, []).append(record)

            # Build BM25 bag of words with field weighting (title & IDs weighted 3x)
            weighted_text = " ".join([
                rule_id, rule_id, rule_id,
                adapter_str or "", adapter_str or "",
                category,
                " ".join(devices), " ".join(devices),
                title, title,
                text,
            ])
            tokens = tokenize(weighted_text)
            counts = Counter(tokens)
            self._doc_tokens.append(counts)
            self._doc_lens.append(sum(counts.values()))
            for tok in counts:
                self._df[tok] += 1

        total_docs = len(self.records)
        self._avg_dl = (sum(self._doc_lens) / total_docs) if total_docs else 1.0

    @property
    def total_rules(self) -> int:
        return len(self.records)

    @property
    def total_runtime_families(self) -> int:
        return len(self.runtime_rules)

    def search(
        self,
        query: str,
        *,
        device: str | None = None,
        rule_ids: list[str] | None = None,
        fields: list[str] | None = None,
        top_k: int = 5,
    ) -> list[dict[str, Any]]:
        """Hybrid search combining exact Rule ID / Runtime Adapter / Device + BM25."""
        if not self.records:
            return []

        q_norm = normalize_text(query)
        q_tokens = tokenize(query)
        explicit_ids = {
            m.upper()
            for m in re.findall(r"\b(?:NTA2?-[A-Z0-9]+-\d+|NET-[A-Z0-9]+-\d+)\b", str(query or ""), flags=re.I)
        }
        if rule_ids:
            explicit_ids.update(str(rid).strip().upper() for rid in rule_ids if rid)

        target_dev_norm = normalize_text(device).replace(" ", "_") if device else None
        field_tokens = set(tokenize(" ".join(fields or [])))

        # Identify boosted categories from query keywords
        boosted_categories: set[str] = set()
        for phrase, cats in TOPIC_CATEGORY_BOOSTS.items():
            if phrase in q_norm:
                boosted_categories.update(cats)

        n_docs = len(self.records)
        k1 = 1.5
        b = 0.75

        scored: list[tuple[float, int]] = []
        for idx, rec in enumerate(self.records):
            score = 0.0
            rid_upper = rec["rule_id"].upper()
            adapter_upper = rec["runtime_adapter"] or ""

            # 1. Exact Rule ID match in query or active findings
            if rid_upper in explicit_ids:
                score += 45.0
            if adapter_upper and adapter_upper in explicit_ids:
                score += 22.0

            # 2. Device match boost / mismatch penalty when a device is specified
            if target_dev_norm:
                dev_norms = rec["devices_norm"]
                aliases = {target_dev_norm}
                if target_dev_norm.startswith("vpc_"):
                    aliases.add(target_dev_norm.removeprefix("vpc_"))
                elif target_dev_norm in {"it", "kt", "guess"}:
                    aliases.add(f"vpc_{target_dev_norm}")
                if dev_norms & aliases:
                    score += 14.0
                elif dev_norms and explicit_ids and adapter_upper in explicit_ids:
                    # Prefer the adapter instance for the target device over another device's instance
                    score -= 8.0

            # 3. Field token overlap (e.g., e0/0, ip_address, ospf, static_routes)
            if field_tokens:
                doc_counts = self._doc_tokens[idx]
                overlap = sum(1 for ft in field_tokens if ft in doc_counts)
                score += overlap * 3.5

            # 4. Category topic boost
            if rec["category"] in boosted_categories:
                score += 4.5

            # 5. Scope preference: prioritize rules matching the current topology
            if rec["scope"] in ("current_topology_match", "new_contextual"):
                score += 1.2

            # 6. BM25 lexical score
            doc_counts = self._doc_tokens[idx]
            dl = self._doc_lens[idx] or 1
            for tok in q_tokens:
                tf = doc_counts.get(tok, 0)
                if not tf:
                    continue
                df = self._df.get(tok, 0)
                idf = math.log(1.0 + (n_docs - df + 0.5) / (df + 0.5))
                denom = tf + k1 * (1.0 - b + b * (dl / self._avg_dl))
                score += idf * ((tf * (k1 + 1.0)) / denom)

            if score > 1.25:
                scored.append((score, idx))

        scored.sort(key=lambda pair: (-pair[0], self.records[pair[1]]["rule_id"]))

        # Deduplicate near-identical titles while keeping diverse rule IDs
        results: list[dict[str, Any]] = []
        seen_ids: set[str] = set()
        for score, idx in scored:
            rec = self.records[idx]
            rid = rec["rule_id"]
            if rid in seen_ids:
                continue
            seen_ids.add(rid)
            results.append({
                "rule_id": rid,
                "runtime_adapter": rec["runtime_adapter"],
                "category": rec["category"],
                "category_name": rec["category_name"],
                "title": rec["title"],
                "devices": rec["devices"],
                "readiness": rec["readiness"],
                "scope": rec["scope"],
                "diagnostic_commands": rec["diagnostic_commands"],
                "possible_causes": rec["possible_causes"],
                "recommended_actions": rec["recommended_actions"],
                "text": rec["text"],
                "score": round(score, 2),
            })
            if len(results) >= top_k:
                break
        return results


_INDEX_CACHE: dict[tuple[str, float], CatalogRAGIndex] = {}


def get_rag_index(root: Path = ROOT) -> CatalogRAGIndex:
    """Return a cached CatalogRAGIndex, reloading automatically if the JSONL changes."""
    root_path = Path(root).resolve()
    rag_path = root_path / "rules" / "catalog_2000_rag.jsonl"
    mtime = rag_path.stat().st_mtime if rag_path.is_file() else 0.0
    cache_key = (str(root_path), mtime)
    if cache_key not in _INDEX_CACHE:
        _INDEX_CACHE.clear()
        _INDEX_CACHE[cache_key] = CatalogRAGIndex(root_path)
    return _INDEX_CACHE[cache_key]
