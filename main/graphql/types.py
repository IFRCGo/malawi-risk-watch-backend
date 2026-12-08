import strawberry
from django.db.models.fields.files import FieldFile

from main.graphql.context import Info


@strawberry.type
class FileType:
    """A stored file, with an absolute URL so clients need not know where storage lives."""

    name: str

    @strawberry.field
    def url(self, root: strawberry.Parent[FieldFile], info: Info) -> str:
        # NOTE: local storage gives a path such as /media/x.csv; cloud storage URLs are already absolute and kept as is
        return info.context.request.build_absolute_uri(root.url)
