from __future__ import annotations

from typing import TYPE_CHECKING

from django.contrib.auth.models import User
from django.contrib.gis.geos import Point
from django.contrib.gis.serializers import geojson
from rest_framework import serializers
from rest_framework.exceptions import PermissionDenied

from uvdat.core.frame_previews.lookup import layer_default_multiframe_previews
from uvdat.core.frame_previews.preview_regeneration import (
    get_layer_preview_status,
    get_layer_style_preview_status,
)
from uvdat.core.models import (
    Basemap,
    Bookmark,
    Chart,
    Colormap,
    Dataset,
    DatasetTag,
    FileItem,
    Layer,
    LayerFrame,
    LayerStyle,
    Network,
    NetworkAnimation,
    NetworkComponent,
    NetworkNode,
    NetworkState,
    Project,
    RasterData,
    Region,
    TaskResult,
    VectorData,
)

if TYPE_CHECKING:
    from django.core.files import File
    from rest_framework.request import Request


class UserSerializer(serializers.ModelSerializer):
    class Meta:
        model = User
        fields = ["id", "username", "first_name", "last_name"]


class MeSerializer(serializers.ModelSerializer):
    class Meta:
        model = User
        fields = ["id", "username", "first_name", "last_name", "is_superuser"]


class BasemapSerializer(serializers.ModelSerializer):
    class Meta:
        model = Basemap
        fields = "__all__"


class ProjectPermissionsSerializer(serializers.Serializer):
    owner_id = serializers.IntegerField()
    collaborator_ids = serializers.ListField(child=serializers.IntegerField())
    follower_ids = serializers.ListField(child=serializers.IntegerField())

    def validate(self, attrs):
        collaborators = set(attrs["collaborator_ids"])
        followers = set(attrs["follower_ids"])
        owner = attrs["owner_id"]

        if collaborators & followers or owner in (collaborators | followers):
            raise serializers.ValidationError(
                "A user cannot have multiple permissions on a single project"
            )

        return super().validate(attrs)


class ProjectSerializer(serializers.ModelSerializer):
    default_map_center = serializers.SerializerMethodField("get_center")
    owner = serializers.SerializerMethodField("get_owner")
    collaborators = serializers.SerializerMethodField("get_collaborators")
    followers = serializers.SerializerMethodField("get_followers")

    def get_center(self, obj):
        # Web client expects Lon, Lat
        if obj.default_map_center:
            return [obj.default_map_center.x, obj.default_map_center.y]
        return None

    def get_owner(self, obj: Project):
        return UserSerializer(obj.owner()).data

    def get_collaborators(self, obj: Project):
        return [UserSerializer(user).data for user in obj.collaborators()]

    def get_followers(self, obj: Project):
        return [UserSerializer(user).data for user in obj.followers()]

    def to_internal_value(self, data):
        center = data.get("default_map_center")
        data = super().to_internal_value(data)
        if isinstance(center, list):
            data["default_map_center"] = Point(center[0], center[1])
        return data

    def validate_allow_unauthenticated(self, value):
        request = self.context.get("request")
        if value and not request.user.is_superuser:
            raise PermissionDenied("Only superusers can allow unauthenticated access to a project.")
        return value

    class Meta:
        model = Project
        fields = "__all__"


class TagsField(serializers.Field):
    def to_internal_value(self, data):
        if not isinstance(data, list) or any(not isinstance(v, str) for v in data):
            raise serializers.ValidationError(
                "Dataset tags must be expressed as a list of strings."
            )
        for tag in data:
            DatasetTag.objects.get_or_create(tag=tag)
        return DatasetTag.objects.filter(tag__in=data)

    def to_representation(self, value):
        return [t.tag for t in value.all()]


class DatasetSerializer(serializers.ModelSerializer):
    owner = serializers.SerializerMethodField("get_owner")
    n_layers = serializers.SerializerMethodField("get_n_layers")
    tags = TagsField()

    def get_owner(self, obj):
        owner = obj.owner()
        if owner is not None:
            return UserSerializer(owner).data
        return None

    def get_n_layers(self, obj):
        return Layer.objects.filter(dataset=obj).count()

    class Meta:
        model = Dataset
        fields = "__all__"


class FileItemSerializer(serializers.ModelSerializer):
    def validate_file(self, value: File) -> File:
        request: Request = self.context["request"]
        if not request.user.is_superuser and value.size > 2 * 1024 * 1024 * 1024:
            raise serializers.ValidationError(
                "Non-superusers are limited to a maximum of 2 GB for file uploads.",
                code="too_large",
            )

        return value

    class Meta:
        model = FileItem
        fields = "__all__"
        extra_kwargs = {
            "dataset": {"allow_null": True, "required": False},
            "chart": {"allow_null": True, "required": False},
        }


class ChartSerializer(serializers.ModelSerializer):
    class Meta:
        model = Chart
        fields = "__all__"


class ColormapSerializer(serializers.ModelSerializer):
    class Meta:
        model = Colormap
        fields = "__all__"


def _omit_null_field(data: dict, field: str) -> None:
    if data.get(field) is None:
        data.pop(field, None)


class LayerStyleSerializer(serializers.ModelSerializer):
    # Client-computed django-large-image style JSON; write-only (used for previews).
    raster_style_params = serializers.JSONField(required=False, allow_null=True, write_only=True)

    def to_representation(self, instance):
        data = super().to_representation(instance)
        data["style_spec"] = instance.repr_style_configs()
        return data

    def create(self, validated_data):
        style_spec = self.initial_data.pop("style_spec", None)
        instance = super().create(validated_data)
        instance.save_style_configs(style_spec)
        return instance

    def update(self, instance, validated_data):
        style_spec = self.initial_data.pop("style_spec", None)
        if style_spec is not None:
            instance.save_style_configs(style_spec)
        return super().update(instance, validated_data)

    class Meta:
        model = LayerStyle
        exclude = ["default_frame", "opacity"]


class LayerStyleWithPreviewsSerializer(LayerStyleSerializer):
    multiframe_previews = serializers.SerializerMethodField()
    preview_status = serializers.SerializerMethodField()

    def _preview_layer(self, obj):
        return self.context.get("preview_layer") or obj.layer

    def get_preview_status(self, obj):
        return get_layer_style_preview_status(obj)

    def get_multiframe_previews(self, obj):
        if get_layer_style_preview_status(obj) != "ready":
            return None
        return obj.multiframe_previews(layer=self._preview_layer(obj))

    def to_representation(self, instance):
        data = super().to_representation(instance)
        _omit_null_field(data, "multiframe_previews")
        _omit_null_field(data, "preview_status")
        return data


class LayerSerializer(serializers.ModelSerializer):
    default_style = serializers.SerializerMethodField("get_project_default_style")
    multiframe_previews = serializers.SerializerMethodField()
    preview_status = serializers.SerializerMethodField()

    def get_project_default_style(self, obj):
        request = self.context.get("request")
        if request is not None:
            project_id = request.query_params.get("project")
            if project_id is not None:
                style = obj.styles.filter(project__id=project_id, is_default=True).first()
                if style is not None:
                    return LayerStyleSerializer(style).data
        return None

    def get_preview_status(self, obj):
        request = self.context.get("request")
        project = None
        if request is not None:
            project_id = request.query_params.get("project")
            if project_id is not None:
                project = Project.objects.get(id=project_id)
        return get_layer_preview_status(obj, project)

    def get_multiframe_previews(self, obj):
        request = self.context.get("request")
        project = None
        if request is not None:
            project_id = request.query_params.get("project")
            if project_id is not None:
                project = Project.objects.get(id=project_id)
        if get_layer_preview_status(obj, project) != "ready":
            return None
        return layer_default_multiframe_previews(obj, project)

    def to_representation(self, instance):
        data = super().to_representation(instance)
        _omit_null_field(data, "multiframe_previews")
        _omit_null_field(data, "preview_status")
        return data

    class Meta:
        model = Layer
        fields = [
            "id",
            "name",
            "metadata",
            "dataset",
            "default_style",
            "multiframe_previews",
            "preview_status",
        ]


class VectorDataSerializer(serializers.ModelSerializer):
    file_size = serializers.SerializerMethodField("get_file_size")

    def get_file_size(self, obj):
        if obj.geojson_data:
            return obj.geojson_data.size
        return -1

    class Meta:
        model = VectorData
        fields = "__all__"


class RasterDataSerializer(serializers.ModelSerializer):
    file_size = serializers.SerializerMethodField("get_file_size")

    def get_file_size(self, obj):
        if obj.cloud_optimized_geotiff:
            return obj.cloud_optimized_geotiff.size
        return -1

    # make sure metadata is either None or a dictionary
    def validate_metadata(self, value):
        if value is not None and not isinstance(value, dict):
            raise serializers.ValidationError("Must be a dictionary.")
        return value

    class Meta:
        model = RasterData
        fields = "__all__"


class LayerFrameSerializer(serializers.ModelSerializer):
    vector = serializers.PrimaryKeyRelatedField(
        queryset=VectorData.objects.all(), allow_null=True, required=False
    )
    raster = serializers.PrimaryKeyRelatedField(
        queryset=RasterData.objects.all(), allow_null=True, required=False
    )

    class Meta:
        model = LayerFrame
        fields = "__all__"

    # creating a layer frame requires IDs for `vector` and `raster`
    # but when retrieving a layer frame you will get the full objects
    def to_representation(self, instance):
        ret = super().to_representation(instance)
        ret["vector"] = VectorDataSerializer(instance.vector).data if instance.vector else None
        ret["raster"] = RasterDataSerializer(instance.raster).data if instance.raster else None
        return ret


class RegionSerializer(serializers.ModelSerializer):
    boundary = serializers.SerializerMethodField("get_boundary")

    def get_boundary(self, obj):
        return obj.boundary.coords

    class Meta:
        model = Region
        fields = "__all__"


class RegionFeatureCollectionSerializer(geojson.Serializer):
    # Override this method to ensure the pk field is a number instead of a string
    def get_dump_object(self, obj):
        val = super().get_dump_object(obj)
        val["properties"]["id"] = int(val["properties"].pop("pk"))

        return val


class TaskResultSerializer(serializers.ModelSerializer):
    name = serializers.SerializerMethodField("get_name")

    def get_name(self, obj):
        if obj.name and obj.created:
            timestamp = obj.created.strftime("%Y-%m-%d %I:%M %p UTC")
            return f"{timestamp} - {obj.name}"
        return obj.name

    class Meta:
        model = TaskResult
        fields = "__all__"


class NetworkSerializer(serializers.ModelSerializer):
    dataset = serializers.SerializerMethodField("get_dataset")
    counts = serializers.SerializerMethodField("get_counts")

    def get_dataset(self, obj):
        return obj.vector_data.dataset.id

    def get_counts(self, obj):
        return {
            "nodes": obj.nodes.count(),
            "edges": obj.edges.count(),
        }

    class Meta:
        model = Network
        fields = "__all__"


class NetworkAnimationSerializer(serializers.ModelSerializer):
    task_result = TaskResultSerializer(read_only=True)

    class Meta:
        model = NetworkAnimation
        fields = "__all__"


class NetworkNodeSerializer(serializers.ModelSerializer):
    class Meta:
        model = NetworkNode
        fields = ["id", "name", "metadata"]


class NetworkComponentSerializer(serializers.ModelSerializer):
    class Meta:
        model = NetworkComponent
        fields = ["id", "nodes"]


class NetworkStateSerializer(serializers.ModelSerializer):
    components = NetworkComponentSerializer(many=True, read_only=True)

    class Meta:
        model = NetworkState
        fields = "__all__"


class AnalysisTypeSerializer(serializers.Serializer):
    name = serializers.CharField(max_length=255)
    db_value = serializers.CharField(max_length=25)
    description = serializers.CharField(max_length=255)
    details = serializers.CharField(max_length=2048, allow_null=True)
    attribution = serializers.CharField(max_length=255)
    input_options = serializers.JSONField()
    input_defaults = serializers.JSONField()
    optional_inputs = serializers.JSONField()
    input_types = serializers.JSONField()
    output_types = serializers.JSONField()


class BookmarkSerializer(serializers.ModelSerializer):
    map_center = serializers.SerializerMethodField("get_center")

    def get_center(self, obj):
        # Web client expects Lon, Lat
        if obj.map_center:
            return [obj.map_center.x, obj.map_center.y]
        return None

    def to_internal_value(self, data):
        center = data.get("map_center")
        data = super().to_internal_value(data)
        if isinstance(center, list):
            data["map_center"] = Point(center[0], center[1])
        return data

    class Meta:
        model = Bookmark
        fields = "__all__"
