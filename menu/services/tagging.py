import re
from collections import defaultdict
from dataclasses import dataclass
from difflib import SequenceMatcher
from typing import Iterable, List, Optional, Set

from django.db.models import Count

from menu.models import MenuCategory
from menu.models.categories import GlobalTag


def _normalize(text: str) -> str:
    text = (text or "").lower().strip()
    text = re.sub(r"[^a-z0-9\s]", "", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text


def _token_overlap(a: str, b: str) -> float:
    """Jaccard similarity on word sets — catches 'Grilled Chicken' vs 'Chicken'."""
    tokens_a, tokens_b = set(a.split()), set(b.split())
    if not tokens_a or not tokens_b:
        return 0.0
    return len(tokens_a & tokens_b) / len(tokens_a | tokens_b)


def _whole_phrase_contained(shorter: str, longer: str) -> bool:
    """True if `shorter` appears as a whole word/phrase inside `longer`."""
    return bool(re.search(rf"\b{re.escape(shorter)}\b", longer))


def _similarity_score(category_name: str, tag_name: str) -> float:
    a, b = _normalize(category_name), _normalize(tag_name)
    if not a or not b:
        return 0.0
    if a == b:
        return 1.0
    if _whole_phrase_contained(a, b) or _whole_phrase_contained(b, a):
        return 0.9
    ratio = SequenceMatcher(None, a, b).ratio()
    overlap = _token_overlap(a, b)
    return max(ratio, overlap)


@dataclass
class TagSuggestion:
    tag_id: int
    name: str
    score: float


def suggest_tags_for_category(
    category_name: str,
    all_tags: Iterable[GlobalTag],
    threshold: float = 0.5,
    limit: int = 3,
    exclude_ids: Optional[Set[int]] = None,
) -> List[TagSuggestion]:
    excluded = exclude_ids or set()
    scored = []
    for tag in all_tags:
        if tag.id in excluded:
            continue
        score = _similarity_score(category_name, tag.name)
        if score >= threshold:
            scored.append(
                TagSuggestion(tag_id=tag.id, name=tag.name, score=round(score, 2))
            )
    scored.sort(key=lambda s: (-s.score, s.name))
    return scored[:limit]


def suggest_tags_for_business(business, threshold: float = 0.5, limit: int = 3):
    """
    Walk every MenuCategory belonging to `business` (across all its menus)
    and return, per category: its current tags + best-matching suggestions.
    """
    all_tags = list(GlobalTag.objects.all())
    categories = (
        MenuCategory.objects
        .filter(menu__business=business)
        .select_related("menu")
        .prefetch_related("global_tags")
        .order_by("menu__name", "sort_order")
    )

    results = []
    for category in categories:
        # Iterate prefetched cache instead of calling .values(), which triggers N+1 queries
        current = [{"id": t.id, "name": t.name} for t in category.global_tags.all()]
        current_ids = {t["id"] for t in current}

        suggestions = suggest_tags_for_category(
            category.name,
            all_tags,
            threshold=threshold,
            limit=limit,
            exclude_ids=current_ids,
        )

        results.append({
            "menu_id": category.menu_id,
            "menu_name": category.menu.name,
            "category_id": category.id,
            "category_name": category.name,
            "current_tags": current,
            "suggested_tags": [
                {"id": s.tag_id, "name": s.name, "score": s.score}
                for s in suggestions
            ],
        })
    return results


def find_new_tag_candidates(
    threshold: float = 0.5,
    min_usage: int = 1,
    cluster_threshold: float = 0.75,
):
    existing_tags = list(GlobalTag.objects.all())

    # Distinct category names platform-wide, with how many rows use each
    category_counts = (
        MenuCategory.objects
        .values("name")
        .annotate(usage_count=Count("id"))
        .order_by("-usage_count")
    )

    # First fold exact case/punctuation/whitespace variants together
    normalized_buckets = defaultdict(lambda: {"variants": [], "usage_count": 0})
    for row in category_counts:
        raw_name, count = row["name"], row["usage_count"]
        norm = _normalize(raw_name)
        if not norm:
            continue
        bucket = normalized_buckets[norm]
        bucket["variants"].append((raw_name, count))
        bucket["usage_count"] += count

    # Sort normalized groups by total usage desc; keep only those not matching any existing tag
    unmatched = []
    for norm, bucket in sorted(
        normalized_buckets.items(),
        key=lambda kv: (-kv[1]["usage_count"], kv[0]),
    ):
        best_score = max(
            (_similarity_score(norm, t.name) for t in existing_tags),
            default=0.0,
        )
        if best_score < threshold:
            # Highest-usage raw variant becomes display name
            variants_sorted = sorted(bucket["variants"], key=lambda v: (-v[1], v[0]))
            unmatched.append({
                "norm": norm,
                "display_name": variants_sorted[0][0].strip(),
                "raw_names": [v[0] for v in variants_sorted],
                "usage_count": bucket["usage_count"],
            })

    # Cluster near-duplicate unmatched names together
    clusters = []
    used = set()
    for i, item in enumerate(unmatched):
        if item["norm"] in used:
            continue
        cluster = {
            "suggested_name": item["display_name"],
            "matched_category_names": list(item["raw_names"]),
            "usage_count": item["usage_count"],
        }
        used.add(item["norm"])
        for other in unmatched[i + 1:]:
            if other["norm"] in used:
                continue
            if _similarity_score(item["norm"], other["norm"]) >= cluster_threshold:
                cluster["matched_category_names"].extend(other["raw_names"])
                cluster["usage_count"] += other["usage_count"]
                used.add(other["norm"])
        if cluster["usage_count"] >= min_usage:
            clusters.append(cluster)

    clusters.sort(key=lambda c: (-c["usage_count"], c["suggested_name"]))
    return clusters
