from django.contrib import admin

from support_center.models import (
    SupportTicket,
    SupportTicketAttachment,
    SupportTicketMessage,
)


admin.site.register(SupportTicket)
admin.site.register(SupportTicketMessage)
admin.site.register(SupportTicketAttachment)
