from django.contrib import admin
from djangoql.admin import DjangoQLSearchMixin
from djangoql.schema import DjangoQLSchema

from .models import AdminArea


class AdminAreaQLSchema(DjangoQLSchema):
    """Stops searches from reaching users through the related recipients."""

    include = (AdminArea,)


@admin.register(AdminArea)
class AdminAreaAdmin(DjangoQLSearchMixin, admin.ModelAdmin):
    djangoql_schema = AdminAreaQLSchema
    list_display = ["pcode", "name", "level", "parent", "country_iso"]
    list_filter = ["level", "country_iso"]
    search_fields = ["name", "pcode"]
    ordering = ["level", "name"]
