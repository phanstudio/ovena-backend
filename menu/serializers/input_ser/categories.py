from django.db import transaction
from rest_framework import serializers

from menu.models.categories import GlobalTag, TagGroup


class CategoryTagsUpdateSerializer(serializers.Serializer):
    tag_ids = serializers.PrimaryKeyRelatedField(
        queryset=GlobalTag.objects.all(),
        many=True,
    )


class GlobalTagCreateSerializer(serializers.Serializer):
    name = serializers.CharField(max_length=100)
    group = serializers.PrimaryKeyRelatedField(
        queryset=TagGroup.objects.all(),
        required=False,
        allow_null=True,
    )

    def validate_name(self, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise serializers.ValidationError("Tag name cannot be blank.")
        return cleaned


class TagSuggestionQuerySerializer(serializers.Serializer):
    threshold = serializers.FloatField(
        required=False, default=0.5, min_value=0.0, max_value=1.0
    )
    limit = serializers.IntegerField(
        required=False, default=3, min_value=1, max_value=50
    )


class NewTagSuggestionQuerySerializer(serializers.Serializer):
    threshold = serializers.FloatField(
        required=False, default=0.5, min_value=0.0, max_value=1.0
    )
    min_usage = serializers.IntegerField(
        required=False, default=1, min_value=1
    )
    cluster_threshold = serializers.FloatField(
        required=False, default=0.75, min_value=0.0, max_value=1.0
    )


class TagGroupSerializer(serializers.ModelSerializer):
    tags_count = serializers.SerializerMethodField()
    tags = serializers.PrimaryKeyRelatedField(
        queryset=GlobalTag.objects.select_related("group").all(),
        many=True,
        required=False,
    )
    allow_reassign = serializers.BooleanField(
        write_only=True, required=False, default=False
    )

    class Meta:
        model = TagGroup
        fields = [
            "id",
            "name",
            "slug",
            "images",
            "tags",
            "tags_count",
            "allow_reassign",
        ]
        read_only_fields = ["id", "slug", "tags_count"]

    def get_tags_count(self, obj) -> int:
        annotated = getattr(obj, "tags_count_annotated", None)
        if annotated is not None:
            return annotated
        # Uses prefetch_related("tags") cache without extra COUNT(*) queries
        return len(obj.tags.all())

    def validate_name(self, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise serializers.ValidationError("Tag group name cannot be blank.")
        qs = TagGroup.objects.filter(name__iexact=cleaned)
        if self.instance is not None:
            qs = qs.exclude(pk=self.instance.pk)
        if qs.exists():
            raise serializers.ValidationError(
                "A tag group with this name already exists."
            )
        return cleaned

    def validate(self, attrs):
        tags = attrs.get("tags")
        allow_reassign = attrs.get("allow_reassign", False)
        if tags and not allow_reassign:
            current_pk = self.instance.pk if self.instance is not None else None
            conflicts = [
                f"'{t.name}' (id={t.id}, group='{t.group.name}')"
                for t in tags
                if t.group_id is not None and t.group_id != current_pk
            ]
            if conflicts:
                raise serializers.ValidationError({
                    "tags": (
                        "Some tags already belong to another group: "
                        + ", ".join(conflicts)
                        + ". Pass allow_reassign=true to move them."
                    )
                })
        return attrs

    def update(self, instance, validated_data):
        validated_data.pop("allow_reassign", None)
        tags = validated_data.pop("tags", None)
        with transaction.atomic():
            instance = super().update(instance, validated_data)
            if tags is not None:
                instance.tags.set(tags)
        return instance

    def create(self, validated_data):
        validated_data.pop("allow_reassign", None)
        tags = validated_data.pop("tags", [])
        with transaction.atomic():
            instance = super().create(validated_data)
            if tags:
                instance.tags.set(tags)
        return instance


class GlobalTagSerializer(serializers.ModelSerializer):
    group_name = serializers.CharField(
        source="group.name",
        read_only=True,
        default=None,
    )

    class Meta:
        model = GlobalTag
        fields = [
            "id",
            "name",
            "slug",
            "group",
            "group_name",
        ]
        read_only_fields = ["id", "slug", "group_name"]

    def validate_name(self, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise serializers.ValidationError("Tag name cannot be blank.")
        qs = GlobalTag.objects.filter(name__iexact=cleaned)
        if self.instance is not None:
            qs = qs.exclude(pk=self.instance.pk)
        if qs.exists():
            raise serializers.ValidationError(
                "A global tag with this name already exists."
            )
        return cleaned


class CategorySearchInputSerializer(serializers.Serializer):
    category_id = serializers.IntegerField(min_value=1)  # TagGroup id
    max_distance = serializers.FloatField(
        required=False, default=10.0, min_value=0.1, max_value=100.0
    )
