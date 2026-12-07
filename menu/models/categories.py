import re
import unicodedata

from django.db import models
from django.db.models.functions import Lower


def build_clean_slug(value: str, max_length: int = 50) -> str:
    """
    Build a strict slug: lowercase ASCII alphanumeric + hyphens only.
    All whitespace becomes '-', and all other special characters (including '_')
    are removed. Consecutive hyphens are collapsed and edge hyphens trimmed.
    """
    text = (
        unicodedata.normalize("NFKD", value or "")
        .encode("ascii", "ignore")
        .decode("ascii")
    )
    text = text.lower().strip()
    text = re.sub(r"\s+", "-", text)
    text = re.sub(r"[^a-z0-9-]", "", text)
    text = re.sub(r"-+", "-", text).strip("-")
    return text[:max_length].rstrip("-")


def _generate_unique_slug(instance, fallback: str = "item") -> str:
    max_length = instance._meta.get_field("slug").max_length
    base = build_clean_slug(instance.name, max_length=max_length) or fallback
    qs = instance.__class__.objects.all()
    if instance.pk is not None:
        qs = qs.exclude(pk=instance.pk)

    candidate = base
    counter = 2
    while qs.filter(slug=candidate).exists():
        suffix = f"-{counter}"
        trimmed_base = base[: max_length - len(suffix)].rstrip("-") or fallback
        candidate = f"{trimmed_base}{suffix}"
        counter += 1
    return candidate


class TagGroup(models.Model):
    """
    Platform-wide, curated taxonomy group used for cross-business search/discovery.
    Not owned by any single business. Kept admin-managed to avoid
    near-duplicate sprawl (Burger / Burgers / burger).
    """
    name = models.CharField(max_length=100, unique=True)
    slug = models.SlugField(unique=True, blank=True)
    images = models.ImageField(upload_to="categories/images/", null=True, blank=True)

    class Meta:
        ordering = ["name"]
        constraints = [
            models.UniqueConstraint(
                Lower("name"),
                name="unique_taggroup_name_ci",
            ),
        ]

    def save(self, *args, **kwargs):
        self.name = (self.name or "").strip()
        self.slug = _generate_unique_slug(self, fallback="group")
        super().save(*args, **kwargs)

    def __str__(self):
        return self.name


class GlobalTag(models.Model):
    """
    Platform-wide, curated tag used for cross-business search/discovery.
    Not owned by any single business. Kept admin-managed to avoid
    near-duplicate sprawl (Burger / Burgers / burger).
    """
    name = models.CharField(max_length=100, unique=True)
    slug = models.SlugField(unique=True, blank=True)

    group = models.ForeignKey(
        TagGroup,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="tags",
    )

    class Meta:
        ordering = ["name"]
        constraints = [
            models.UniqueConstraint(
                Lower("name"),
                name="unique_globaltag_name_ci",
            ),
        ]

    def save(self, *args, **kwargs):
        self.name = (self.name or "").strip()
        self.slug = _generate_unique_slug(self, fallback="tag")
        super().save(*args, **kwargs)

    def __str__(self):
        return self.name
