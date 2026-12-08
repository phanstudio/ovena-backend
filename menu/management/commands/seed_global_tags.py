"""
Run with: python manage.py seed_global_tags
Idempotent — safe to re-run, get_or_create skips anything that exists.
Seeds TagGroups and starter GlobalTags linked to their default groups.
Existing tags that already have a group assigned are left untouched.
"""

from django.core.management.base import BaseCommand


SEED_TAG_GROUPS = {
    "Food Type": [
        "Burgers", "Pizza", "Sushi", "Sandwiches", "Salads", "Pasta", "Tacos",
        "Noodles", "Soups", "Seafood", "Steak", "BBQ", "Fried Chicken", "Wings",
        "Ribs", "Kebabs", "Shawarma", "Burritos", "Wraps", "Breakfast", "Brunch",
        "Desserts", "Ice Cream", "Bakery", "Pastries", "Cakes",
    ],
    "Drinks": [
        "Coffee", "Tea", "Smoothies", "Juices", "Cocktails", "Beer", "Wine", "Drinks",
    ],
    "Cuisine": [
        "Italian", "Chinese", "Japanese", "Indian", "Mexican", "Thai", "Korean",
        "Vietnamese", "Lebanese", "Turkish", "Nigerian", "Continental", "American",
        "French", "Mediterranean", "Ethiopian", "Caribbean", "Fusion",
    ],
    "Local Dishes": [
        "Jollof Rice", "Suya", "Amala", "Efo Riro", "Pepper Soup", "Small Chops",
        "Fried Rice", "Pounded Yam", "Egusi", "Asun", "Moin Moin",
    ],
    "Dietary": [
        "Vegan", "Vegetarian", "Gluten-Free", "Halal", "Keto", "Low-Carb",
        "Organic", "Dairy-Free",
    ],
    "Meal Style": [
        "Fast Food", "Fine Dining", "Casual Dining", "Buffet", "Grill",
        "Street Food", "Kids Menu", "Combo Meals", "Family Meals",
        "Party Packs", "Catering",
    ],
}

# Flat list preserved for backwards compatibility with any imports
SEED_TAGS = [tag for tags in SEED_TAG_GROUPS.values() for tag in tags]


class Command(BaseCommand):
    help = "Seed TagGroup and GlobalTag with a common starter set. Safe to re-run."

    def handle(self, *args, **options):
        from menu.models.categories import GlobalTag, TagGroup

        groups_created = 0
        tags_created = 0
        tags_linked = 0

        for group_name, tag_names in SEED_TAG_GROUPS.items():
            group = TagGroup.objects.filter(name__iexact=group_name).first()
            if group is None:
                group = TagGroup.objects.create(name=group_name)
                groups_created += 1

            for name in tag_names:
                tag = GlobalTag.objects.filter(name__iexact=name).first()
                if tag is None:
                    GlobalTag.objects.create(name=name, group=group)
                    tags_created += 1
                elif tag.group_id is None:
                    tag.group = group
                    tag.save(update_fields=["group"])
                    tags_linked += 1

        self.stdout.write(
            self.style.SUCCESS(
                f"Seeded {groups_created} new tag groups, {tags_created} new tags, "
                f"and linked {tags_linked} ungrouped tags "
                f"({len(SEED_TAGS) - tags_created} already existed)."
            )
        )
