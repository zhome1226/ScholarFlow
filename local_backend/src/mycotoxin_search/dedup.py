from __future__ import annotations

from .models import Paper, digest, normalize_doi


def merge_records(records: list[dict]) -> tuple[list[Paper], list[dict]]:
    """Exact identifier unions only, with incompatible identity joins blocked.

    Titles are never sufficient for automatic merging. All original observations
    remain in the execution payloads, including alternative titles/abstracts.
    """
    groups: list[list[Paper]] = []
    conflicts = []
    for value in records:
        paper = Paper.model_validate(value)
        paper.doi = normalize_doi(paper.doi)
        ids = {(k, getattr(paper, k)) for k in ("doi", "pmid", "pmcid") if getattr(paper, k)}
        ids |= {("native:" + o.source, o.native_id) for o in paper.origins}
        matches = []
        for i, group in enumerate(groups):
            existing = {(k, getattr(p, k)) for p in group for k in ("doi", "pmid", "pmcid") if getattr(p, k)}
            existing |= {("native:" + o.source, o.native_id) for p in group for o in p.origins}
            if ids & existing:
                matches.append(i)
        members = [paper] + [p for i in matches for p in groups[i]]
        bad_fields = [k for k in ("doi", "pmid", "pmcid") if len({getattr(p, k) for p in members if getattr(p, k)}) > 1]
        if matches and bad_fields:
            conflict = {"fields": bad_fields, "origins": [o.model_dump() for p in members for o in p.origins]}
            conflicts.append(conflict)
            paper.conflicts = sorted(set(paper.conflicts + bad_fields))
            for i in matches:
                for old_paper in groups[i]:
                    old_paper.conflicts = sorted(set(old_paper.conflicts + bad_fields))
            groups.append([paper])
        elif matches:
            for i in sorted(matches, reverse=True):
                groups.pop(i)
            groups.append(members)
        else:
            groups.append([paper])
    output = []
    for group in groups:
        best = max(group, key=lambda p: (len(p.abstract), len(p.title), p.title, p.abstract))
        merged = best.model_copy(deep=True)
        for k in ("doi", "pmid", "pmcid", "journal", "year"):
            setattr(merged, k, next((getattr(p, k) for p in group if getattr(p, k)), None if k in ("doi", "pmid", "pmcid") else ""))
        origins = {digest(o.model_dump()): o for p in group for o in p.origins}
        merged.origins = [origins[k] for k in sorted(origins)]
        merged.conflicts = sorted({c for p in group for c in p.conflicts})
        merged.paper_id = "paper_" + digest({"doi": merged.doi, "pmid": merged.pmid, "pmcid": merged.pmcid,
            "fallback": sorted({(o.source, o.native_id) for o in merged.origins}) if not (merged.doi or merged.pmid or merged.pmcid) else None,
            "conflict_origins": sorted({(o.source, o.native_id) for o in merged.origins}) if merged.conflicts else None})[:20]
        output.append(merged)
    return sorted(output, key=lambda p: p.paper_id), conflicts
