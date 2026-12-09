import csv
import json
import logging
import zipfile
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError
from django.core.paginator import Paginator
from django.core.serializers.json import DjangoJSONEncoder
from django.db.models import Count, F, Prefetch, Q
from django.http import (FileResponse,Http404,HttpResponse,JsonResponse,HttpResponseForbidden)
from django.shortcuts import (get_object_or_404,redirect,render,)
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_GET, require_POST

import pandas as pd
import logging

from io import BytesIO

from django.http import HttpResponse
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db.models import F
from django.shortcuts import redirect
from django.urls import reverse
from django.utils import timezone

from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
from openpyxl.utils import get_column_letter

logger = logging.getLogger(__name__)

from core.models import (
    Application,
    ApplicationQuantifiableDeliverable,
    ApplicationSupport,
    ApplicationTRLStage,
    KnowledgePartner,
    KnowledgePartnerAssignment,
    PartnerMilestoneTemplate,
    QuantifiableDeliverable,
    QuantifiableDeliverableAttachment,
    SupportOption,
    TACMeeting,
    TRLDefinition,
    Applicant,
)

from . import services

logger = logging.getLogger(__name__)
MAX_FILE_SIZE = 1 * 1024 * 1024  # 1 MB
ALLOWED_EXTENSIONS = {".pdf", ".doc", ".docx"}

@login_required
def applications(request):

    # 1. Base queryset (role-based access)
    base_qs = services.apply_dashboard_filters(
        request,
        include_medtech_type=False
    )

    # 2. MedTech category selection
    valid_types = [
        value for value, label in Application.MedTechType.choices
    ]

    selected_medtech_type = request.GET.get("medtech_type", "")

    if selected_medtech_type not in valid_types:
        selected_medtech_type = valid_types[0] if valid_types else ""

    # 3. MedTech category tabs with counts
    medtech_tabs = []

    for value, label in Application.MedTechType.choices:
        medtech_tabs.append({
            "value": value,
            "label": label,
            "count": base_qs.filter(medtech_type=value).count(),
        })

    # 4. Apply MedTech category filter
    qs = base_qs

    if selected_medtech_type:
        qs = qs.filter(medtech_type=selected_medtech_type)

    # 5. Search filter
    search_query = request.GET.get("q", "").strip()

    if search_query:
        qs = qs.filter(
            Q(reference_no__icontains=search_query) |
            Q(technology_name__icontains=search_query) |
            Q(applicant__name__icontains=search_query)
        )

    # 6. Subcategory filter
    valid_subtypes = [
        value for value, label
        in Application.MedTechSubCategoryType.choices
    ]

    selected_subtype = request.GET.get("subtype", "")

    if selected_subtype not in valid_subtypes:
        selected_subtype = ""

    if selected_subtype:
        qs = qs.filter(medtech_subtype=selected_subtype)

    # 7. Support options filter based on selected MedTech Type

    support_options = SupportOption.objects.filter(
        is_active=True,
        medtech_type=selected_medtech_type
    ).order_by("name")

    valid_support_ids = {
        str(option.id) for option in support_options
    }

    selected_support_option = request.GET.get("support_option", "")

    if selected_support_option not in valid_support_ids:
        selected_support_option = ""

    if selected_support_option:
        qs = qs.filter(
            application_supports__support_option_id=selected_support_option
        ).distinct()

    # 8. Quantifiable deliverables filter
    quantifiable_deliverables = QuantifiableDeliverable.objects.filter(
        is_active=True,
        medtech_type=selected_medtech_type
    ).order_by("deliverable")

    valid_deliverable_ids = {
        str(item.id) for item in quantifiable_deliverables
    }

    selected_deliverable = request.GET.get("deliverable", "")

    if selected_deliverable not in valid_deliverable_ids:
        selected_deliverable = ""

    if selected_deliverable:
        qs = qs.filter(
            quantifiable_deliverables__quantifiable_deliverable_id=
            selected_deliverable
        ).distinct()

    # 9. Risk classification filter
    risk_classification_choices = Application.RiskClass.choices

    selected_risk_classification = request.GET.get(
        "risk_classification", ""
    )

    if selected_risk_classification:
        qs = qs.filter(
            risk_classification=selected_risk_classification
        )

    # 10. Generate MedTech tab URLs
    tab_params = request.GET.copy()
    tab_params.pop("medtech_type", None)
    tab_params.pop("page", None)

    for tab in medtech_tabs:
        params = tab_params.copy()
        params["medtech_type"] = tab["value"]
        tab["url"] = f"?{params.urlencode()}"

    # --------------------------------------------------
    # 11. Quantifiable deliverables queryset
    # --------------------------------------------------

    deliverable_qs = (
        ApplicationQuantifiableDeliverable.objects
        .select_related(
            "quantifiable_deliverable",
            "trl_stage__trl",
            "knowledge_partner",
        )
        .prefetch_related("attachments")
        .order_by(
            "trl_stage__trl__level",
            "id",
        )
    )

    # Only Knowledge Partner users see their own assignments
    if request.user.is_support_partner:

        if request.user.knowledge_partner_id:
            deliverable_qs = deliverable_qs.filter(
                knowledge_partner_id=request.user.knowledge_partner_id
            )
        else:
            deliverable_qs = deliverable_qs.none()

    # --------------------------------------------------
    # 12. Optimize application queries
    # --------------------------------------------------
    application_supports_qs = (
        ApplicationSupport.objects
        .filter(
            support_option__medtech_type=selected_medtech_type,
            support_option__is_active=True
        )
        .select_related("support_option")
        .order_by("id")
    )

    applications_qs = (
        qs.select_related(
            "applicant",
            "initial_trl",
            "current_trl",
        )
        .prefetch_related(
            Prefetch(
                "tac_meetings",
                queryset=TACMeeting.objects.order_by(
                    "-meeting_date",
                    "-id",
                ),
            ),
            Prefetch(
                "application_supports",
                queryset=application_supports_qs,
                to_attr="filtered_application_supports",
            ),
            Prefetch(
                "trl_stages",
                queryset=ApplicationTRLStage.objects.select_related(
                    "trl"
                ).order_by("-trl__level", "-id"),
            ),
            Prefetch(
                "quantifiable_deliverables",
                queryset=deliverable_qs,
            ),
        )
        .order_by(
            F("date_received").desc(nulls_last=True),
            "-id",
        )
    )
    # 13. Pagination
    paginator = Paginator(applications_qs, 20)

    applications_page = paginator.get_page(
        request.GET.get("page", 1)
    )

    # 14. Admin check
    is_admin = (
        request.user.is_superuser
        or request.user.is_admin_role
    )

    # 15. Context
    context = {
        "kpis": services.kpi_summary(base_qs),
        "medtech_type_data": services.applications_by_medtech_type(qs),
        "risk_data": services.applications_by_risk_class(qs),
        "status_choices": Application.ApplicationStatus.choices,
        "medtech_type_choices": Application.MedTechType.choices,
        "subtype_choices": Application.MedTechSubCategoryType.choices,
        "medtech_tabs": medtech_tabs,
        "selected_medtech_type": selected_medtech_type,
        "selected_subtype": selected_subtype,
        "search_query": search_query,
        "support_options": support_options,
        "selected_support_option": selected_support_option,
        "quantifiable_deliverables": quantifiable_deliverables,
        "selected_deliverable": selected_deliverable,
        "partners": KnowledgePartner.objects.filter(is_active=True),
        "active_filters": request.GET,
        "applications": applications_page,
        "is_admin": is_admin,
        "risk_classification_choices": risk_classification_choices,
        "selected_risk_classification": selected_risk_classification,
    }

    return render(
        request,
        "dashboard/applications.html",
        context,
    )


@login_required
def overview(request):

    if request.user.is_support_partner:
        return redirect("dashboard:applications")
    qs = services.apply_dashboard_filters(
        request,
        include_trl=True,
        include_medtech_type=True,
        include_subtype=True,
        include_support=True,
        include_deliverable=True,
    )

    # KPI totals.
    total_applications = qs.count()
    total_in_progress = qs.filter(status=Application.ApplicationStatus.IN_PROGRESS).count()
    total_closed = qs.filter(status=Application.ApplicationStatus.CLOSED).count()
    total_completed = qs.filter(status=Application.ApplicationStatus.COMPLTED).count()
    category_portfolio = services.category_wise_portfolio(qs)
    support_rows = (
        ApplicationSupport.objects
        .filter(application__in=qs)
        .values("support_option__name")
        .annotate(total=Count("application_id", distinct=True))
        .order_by("-total")[:10]
    )

    support_chart = {
        "labels": [row["support_option__name"] for row in support_rows],
        "values": [row["total"] for row in support_rows],
    }

    # Deliverable-wise status progress.
    deliverable_rows = (
        ApplicationQuantifiableDeliverable.objects
        .filter(application__in=qs)
        .values("quantifiable_deliverable__deliverable")
        .annotate(
            total=Count("id"),
            completed=Count("id", filter=Q(status="completed")),
            in_progress=Count("id", filter=Q(status="in_progress")),
            pending=Count("id", filter=Q(status="pending")),
        )
        .order_by("quantifiable_deliverable__deliverable")
    )

    deliverable_progress = []
    for row in deliverable_rows:
        total = row["total"]
        deliverable_progress.append({
            "name": row["quantifiable_deliverable__deliverable"],
            "total": total,
            "completed": row["completed"],
            "in_progress": row["in_progress"],
            "pending": row["pending"],
            "completed_percent": round(row["completed"] * 100 / total, 1),
            "in_progress_percent": round(row["in_progress"] * 100 / total, 1),
            "pending_percent": round(row["pending"] * 100 / total, 1),
        })

    # Filter dropdown data.
    support_options = SupportOption.objects.filter(is_active=True).order_by("name")
    quantifiable_deliverables = QuantifiableDeliverable.objects.filter(is_active=True).order_by("deliverable")
    partners = KnowledgePartner.objects.filter(is_active=True).order_by("name")

    # MedTech Subcategory-wise Application Counts

    subcategory_counts = (
        qs.order_by()
        .values("medtech_subtype")
        .annotate(total=Count("pk"))
    )

    subcategory_count_map = {
        row["medtech_subtype"]: row["total"]
        for row in subcategory_counts
    }

    medtech_subcategory_chart = {
        "labels": [
            label
            for value, label in Application.MedTechSubCategoryType.choices
        ],
        "values": [
            subcategory_count_map.get(value, 0)
            for value, label in Application.MedTechSubCategoryType.choices
        ],
    }

    # Applicant Affiliation Type Counts

    affiliation_counts = (
        Applicant.objects
        .values("affiliation_type")
        .annotate(total=Count("id"))
    )

    affiliation_count_map = {
        item["affiliation_type"]: item["total"]
        for item in affiliation_counts
    }

    affiliation_chart = {
        "labels": [
            label
            for value, label in Applicant._meta.get_field(
                "affiliation_type"
            ).choices
        ],
        "values": [
            affiliation_count_map.get(value, 0)
            for value, label in Applicant._meta.get_field(
                "affiliation_type"
            ).choices
        ],
    }

    total_applicants = sum(affiliation_chart["values"])

    # Risk Classification Counts

    risk_counts = (
        qs.order_by()
        .values("risk_classification")
        .annotate(total=Count("pk"))
    )

    risk_count_map = {
        str(item["risk_classification"]).strip().upper(): item["total"]
        for item in risk_counts
    }

    risk_chart = {
        "labels": [
            label
            for value, label in Application.RiskClass.choices
        ],
        "values": [
            risk_count_map.get(value.upper(), 0)
            for value, label in Application.RiskClass.choices
        ],
    }

    total_risk_applications = sum(risk_chart["values"])

    # --------------------------------
    # Applicant State-wise Counts
    # --------------------------------
    state_rows = (
        Applicant.objects
        .exclude(state__isnull=True)
        .exclude(state__exact="")
        .values("state")
        .annotate(total=Count("id"))
        .order_by("-total")[:10]
    )

    state_chart = {
        "labels": [row["state"].strip() for row in state_rows],
        "values": [row["total"] for row in state_rows],
    }
    # --------------------------------
    # Applicant City-wise Counts
    # --------------------------------

    city_rows = (
        Applicant.objects
        .exclude(city__isnull=True)
        .exclude(city__exact="")
        .values("city")
        .annotate(total=Count("id"))
        .order_by("-total")[:10]
    )

    city_chart = {
        "labels": [row["city"].strip() for row in city_rows],
        "values": [row["total"] for row in city_rows],
    }

    # --------------------------------
    # Applicant Gender-wise Counts
    # --------------------------------

    gender_counts = (
        Applicant.objects
        .values("gender")
        .annotate(total=Count("id"))
    )

    gender_count_map = {
        row["gender"]: row["total"]
        for row in gender_counts
    }

    gender_chart = {
        "labels": [
            label
            for value, label in Applicant.Gender.choices
        ],
        "values": [
            gender_count_map.get(value, 0)
            for value, label in Applicant.Gender.choices
        ],
    }

    context = {
        "total_applications": total_applications,
        "total_in_progress": total_in_progress,
        "total_closed": total_closed,
        "total_completed": total_completed,
        "category_portfolio": category_portfolio,
        "support_chart": support_chart,
        "deliverable_progress": deliverable_progress,
        "status_choices": Application.ApplicationStatus.choices,
        "medtech_type_choices": Application.MedTechType.choices,
        "subtype_choices": Application.MedTechSubCategoryType.choices,
        "risk_choices": Application.RiskClass.choices,
        "trl_level_choices": range(1, 10),
        "support_options": support_options,
        "quantifiable_deliverables": quantifiable_deliverables,
        "partners": partners,
        "medtech_subcategory_chart":medtech_subcategory_chart,
        "affiliation_chart": affiliation_chart,
        "total_applicants":total_applicants,
        "risk_chart": risk_chart,
        "total_risk_applications": total_risk_applications,
        "state_chart": state_chart,
        "city_chart": city_chart,
        "gender_chart": gender_chart,
    }

    return render(request, "dashboard/dashboard.html", context)


@login_required
def application_detail(request, pk):
    deliverable_qs = (
        ApplicationQuantifiableDeliverable.objects
        .select_related(
            "quantifiable_deliverable",
            "trl_stage__trl",
            "knowledge_partner",
        )
        .prefetch_related("attachments")
        .order_by("trl_stage__trl__level", "id")
    )

    if request.user.is_support_partner:
        if request.user.knowledge_partner_id:
            deliverable_qs = deliverable_qs.filter(
                knowledge_partner_id=request.user.knowledge_partner_id
            )
        else:
            deliverable_qs = deliverable_qs.none()

    application = get_object_or_404(
        Application.objects
        .select_related(
            "applicant",
            "current_trl",
            "initial_trl",
        )
        .prefetch_related(
            "tac_meetings",
            "trl_stages__partner_assignments__partner",
            "trl_stages__partner_assignments__milestones",

            # Support Requested
            Prefetch(
                "application_supports",
                queryset=ApplicationSupport.objects
                .select_related("support_option")
                .order_by("id"),
            ),

            # Quantifiable Deliverables (Filtered)
            Prefetch(
                "quantifiable_deliverables",
                queryset=deliverable_qs,
            ),
        ),
        pk=pk,
    )

    context = {
        "application": application,
    }

    return render(
        request,
        "dashboard/application_detail.html",
        context,
    )


@login_required
def export_applications(request):
    try:
        qs = services.apply_dashboard_filters(request)
        applications = (
            qs.select_related(
                "applicant",
                "initial_trl",
                "current_trl",
            )
            .prefetch_related(
                "trl_stages__trl",
                "trl_stages__partner_assignments__partner",
                "application_supports__support_option",
                "quantifiable_deliverables__quantifiable_deliverable",
                "quantifiable_deliverables__trl_stage__trl",
                "quantifiable_deliverables__knowledge_partner",
                "quantifiable_deliverables__attachments",
                "tac_meetings",
            )
            .order_by(
                F("date_received").desc(nulls_last=True),
                "-id",
            )
        )

        def clean_values(values):
            """Remove empty and duplicate values."""
            return "; ".join(
                dict.fromkeys(
                    str(value).strip()
                    for value in values
                    if value is not None and str(value).strip()
                )
            )

        def format_date(value):
            if value:
                return value.strftime("%d-%m-%Y")
            return ""

        def format_test_license(value):
            if value is True:
                return "Yes"
            elif value is False:
                return "No"
            return "Not Provided"

        data = []
        for app in applications:
            applicant = app.applicant
            applicant_name = applicant.name if applicant else ""
            innovator_name = (applicant.innovator_name if applicant else "")
            affiliation_type = (applicant.affiliation_type if applicant else "")
            affiliation_name = (applicant.affiliation_name if applicant else "")
            applicant_email = (applicant.email if applicant else "")
            applicant_contact = (applicant.contact_number if applicant else "")
            applicant_address = (applicant.address if applicant else "")
            applicant_city = (applicant.city if applicant else "")
            applicant_gender = (applicant.get_gender_display()if applicant else "")

            trl_stages = []
            trl_stage_statuses = []

            for stage in app.trl_stages.all():
                if stage.trl:
                    trl_stages.append(f"TRL {stage.trl.level}")
                    trl_stage_statuses.append(
                        f"TRL {stage.trl.level}: "
                        f"{stage.get_status_display()}"
                    )

            partner_names = []
            partner_assignment_details = []

            for stage in app.trl_stages.all():

                for assignment in stage.partner_assignments.all():

                    if assignment.partner:

                        partner_names.append(
                            assignment.partner.short_code
                        )

                        partner_assignment_details.append(
                            f"TRL {stage.trl.level if stage.trl else ''} | "
                            f"{assignment.partner.short_code} | "
                            f"Status: {assignment.get_status_display()} | "
                            f"Allotted: {format_date(assignment.date_allotted)} | "
                            f"Connected: {format_date(assignment.date_connected)} | "
                            f"Requested: {assignment.support_requested} | "
                            f"To Be Provided: {assignment.support_to_be_provided} | "
                            f"Provided: {assignment.support_provided} | "
                            f"Remarks: {assignment.advisory_remarks}"
                        )

            support_names = []
            support_statuses = []

            for support in app.application_supports.all():
                if support.support_option:
                    support_names.append(support.support_option.name)

                support_statuses.append(
                    support.get_status_display()
                )

            deliverable_names = []
            deliverable_trls = []
            deliverable_statuses = []
            deliverable_partners = []
            deliverable_remarks = []
            deliverable_attachments = []

            deliverable_details = []

            for item in app.quantifiable_deliverables.all():

                deliverable_name = (
                    item.quantifiable_deliverable.deliverable
                    if item.quantifiable_deliverable
                    else ""
                )

                trl_level = (
                    f"TRL {item.trl_stage.trl.level}"
                    if item.trl_stage and item.trl_stage.trl
                    else ""
                )

                deliverable_status = item.get_status_display()

                partner_name = (
                    item.knowledge_partner.short_code
                    if item.knowledge_partner
                    else ""
                )

                deliverable_names.append(deliverable_name)
                deliverable_trls.append(trl_level)
                deliverable_statuses.append(deliverable_status)
                deliverable_partners.append(partner_name)
                deliverable_remarks.append(item.remarks)

                # Attachment names
                attachment_names = []

                for attachment in item.attachments.all():

                    attachment_names.append(
                        attachment.original_name
                        or attachment.file.name
                    )

                    deliverable_attachments.append(
                        attachment.original_name
                        or attachment.file.name
                    )

                deliverable_details.append(
                    f"Deliverable: {deliverable_name} | "
                    f"TRL: {trl_level} | "
                    f"Status: {deliverable_status} | "
                    f"Knowledge Partner: {partner_name} | "
                    f"Remarks: {item.remarks} | "
                    f"Attachments: {', '.join(attachment_names)}"
                )

            tac_meeting_details = []

            for meeting in app.tac_meetings.all():

                tac_meeting_details.append(
                    f"Meeting Ref: {meeting.meeting_ref_no} | "
                    f"Meeting Date: {format_date(meeting.meeting_date)} | "
                    f"First Response Date: {format_date(meeting.first_response_date)} | "
                    f"First Outcome: {meeting.first_meeting_outcome} | "
                    f"Response Emailed: {format_date(meeting.response_emailed_date)} | "
                    f"Final TAC Response: {meeting.final_tac_response} | "
                    f"Action Taken: {meeting.action_taken}"
                )

            data.append({
                "Reference No": app.reference_no,
                "Date Received": format_date(app.date_received),
                "Innovator Name": innovator_name,
                "Applicant Name": applicant_name,
                "Applicant Type": affiliation_type,
                "Affiliation Name": affiliation_name,
                "Email": applicant_email,
                "Contact Number": applicant_contact,
                "Gender": applicant_gender,
                "Address": applicant_address,
                "City": applicant_city,
                "Technology Name": app.technology_name,
                "MedTech Category": (
                    app.get_medtech_type_display()
                ),
                "MedTech Subcategory": (
                    app.get_medtech_subtype_display()
                ),
                "Intended Use": app.intended_use_statement,
                "Use Environment": app.use_environment,
                "Target Population": app.target_population,
                "Area of Application": app.area_of_application,
                "Risk Classification": (
                    app.get_risk_classification_display()
                ),
                "Device Category": (
                    app.get_device_category_display()
                ),
                "Innovation Stage": (
                    app.get_innovation_stage_display()
                ),
                "Initial Innovation Stage": (
                    app.initial_innovation_stage
                ),
                "Current Innovation Stage": (
                    app.current_innovation_stage
                ),
                "Support Type Requested": (
                    app.support_type_requested
                ),
                "Support Category": (
                    app.get_support_category_display()
                ),
                "Test License Received": (
                    format_test_license(app.test_license_received)
                ),
                "Application Status": (
                    app.get_status_display()
                ),
                "Query": app.query_text,
                "Technology Summary": app.summary_Technology or "",
                "Initial TRL": (
                    f"TRL {app.initial_trl.level}"
                    if app.initial_trl else ""
                ),
                "Initial TRL Date": format_date(app.initial_trl_date),
                "Current TRL": (
                    f"TRL {app.current_trl.level}"
                    if app.current_trl else ""
                ),
                "Current TRL Date": format_date(app.current_trl_date
                ),
                "TRL Stages": clean_values(trl_stages),
                #"TRL Stage Status": clean_values(trl_stage_statuses),

                "Knowledge Partner(s)": clean_values(partner_names),
                "Knowledge Partner Assignment Details": clean_values(partner_assignment_details),
                "Support Requested": clean_values(support_names),
                # "Support Status": clean_values(support_statuses),
                # "Support Attachments": "",
                # "Quantifiable Deliverables": clean_values(deliverable_names),
                # "Quantifiable TRL": clean_values(deliverable_trls),
                # "Quantifiable Status": clean_values(deliverable_statuses),
                # "Quantifiable Knowledge Partner": clean_values(deliverable_partners),
                # "Quantifiable Remarks": clean_values(deliverable_remarks),
                # "Quantifiable Attachments": clean_values(deliverable_attachments),
                # "Quantifiable Deliverable Details": clean_values(deliverable_details),
                "TAC Meeting Details": clean_values(tac_meeting_details),
                "Closure Date": format_date(app.closure_date),
                "Reason For Closure": (app.reason_for_closure or ""),
            })

        # =====================================================
        # 5. CREATE PANDAS DATAFRAME
        # =====================================================

        df = pd.DataFrame(data)
        output = BytesIO()

        filename = (
            f"applications_"
            f"{timezone.localtime():%Y-%m-%d_%H-%M-%S}.xlsx"
        )

        with pd.ExcelWriter(output,engine="openpyxl") as writer:

            df.to_excel(writer,sheet_name="Applications",index=False,na_rep="")
            worksheet = writer.sheets["Applications"]
            for row_number in range(2, worksheet.max_row + 1):
                worksheet.row_dimensions[row_number].height = 20

            header_fill = PatternFill(fill_type="solid",fgColor="1F4E78")
            header_font = Font(bold=True,color="FFFFFF",size=11)

            for cell in worksheet[1]:

                cell.fill = header_fill
                cell.font = header_font
                cell.alignment = Alignment(horizontal="center",vertical="center",wrap_text=True)

            worksheet.freeze_panes = "A2"
            worksheet.auto_filter.ref = worksheet.dimensions
            worksheet.sheet_view.showGridLines = False
            for column_cells in worksheet.columns:
                max_length = 0
                column_letter = get_column_letter(
                    column_cells[0].column
                )

                for cell in column_cells:

                    value = str(cell.value or "")

                    max_length = max(max_length,len(value))

                worksheet.column_dimensions[
                    column_letter
                ].width = min(
                    max_length + 3,
                    45
                )

            worksheet.row_dimensions[1].height = 35
            for row in worksheet.iter_rows(min_row=2):
                for cell in row:
                    cell.alignment = Alignment(
                        vertical="top",
                        wrap_text=True
                    )

            alternate_fill = PatternFill(fill_type="solid",fgColor="F2F6FA")

            for row_number in range(2, worksheet.max_row + 1):
                if row_number % 2 == 0:

                    for cell in worksheet[row_number]:
                        cell.fill = alternate_fill

        output.seek(0)

        response = HttpResponse(
            output.getvalue(),
            content_type=(
                "application/vnd.openxmlformats-officedocument."
                "spreadsheetml.sheet"
            )
        )

        response["Content-Disposition"] = (
            f'attachment; filename="{filename}"'
        )

        return response

    except Exception:
        logger.exception(
            "Application Excel export failed for user %s",
            request.user.pk
        )
        messages.error(
            request,
            "Sorry, Excel export failed. Please try again "
            "or contact support."
        )

        return redirect("dashboard:applications")


@login_required
def deliverable_detail(request, pk):
    item = get_object_or_404(
        ApplicationQuantifiableDeliverable.objects
        .select_related(
            "application",
            "application__applicant",
            "trl_stage",
            "trl_stage__trl",
            "quantifiable_deliverable",
            "knowledge_partner",
        )
        .prefetch_related("attachments"),
        pk=pk,
    )

    is_admin = (
        request.user.is_superuser or request.user.is_admin_role
    )

    if request.method == "POST":

        action = request.POST.get("action")

        # 1. UPDATE STATUS
        if action == "update_status":

            new_status = request.POST.get("status")
            remarks = request.POST.get("remarks", "").strip()

            valid_statuses = [
                value
                for value, label
                in ApplicationQuantifiableDeliverable.Status.choices
            ]

            if new_status not in valid_statuses:
                messages.error(request, "Invalid status selected.")

            elif (
                new_status == ApplicationQuantifiableDeliverable.Status.COMPLETED
                and not item.attachments.exists()
            ):
                messages.error(
                    request,
                    "Cannot mark this deliverable as Completed. "
                    "Please upload at least one attachment first."
                )

            else:
                item.status = new_status
                item.remarks = remarks

                item.save(update_fields=[
                    "status",
                    "remarks",
                    "updated_at",
                ])

                messages.success(
                    request,
                    "Deliverable status updated successfully."
                )

            return redirect(
                "dashboard:deliverable_detail",
                pk=item.pk
            )

        # 2. UPLOAD ATTACHMENTS
        elif action == "upload_attachments":

            uploaded_files = request.FILES.getlist("attachments")
            description = request.POST.get("description", "").strip()

            if not uploaded_files:
                messages.error(
                    request,
                    "Please select at least one file."
                )

            else:
                uploaded_count = 0

                for uploaded_file in uploaded_files:

                    try:
                        # Validate size, extension and file content
                        validate_deliverable_file(uploaded_file)

                        attachment = QuantifiableDeliverableAttachment(
                            application_deliverable=item,
                            file=uploaded_file,
                            original_name=uploaded_file.name,
                            description=description,
                        )

                        attachment.full_clean()
                        attachment.save()

                        uploaded_count += 1

                    except ValidationError as error:
                        messages.error(
                            request,
                            f"{uploaded_file.name}: {' '.join(error.messages)}"
                        )

                if uploaded_count:
                    messages.success(
                        request,
                        f"{uploaded_count} attachment(s) uploaded successfully."
                    )

            return redirect(
                "dashboard:deliverable_detail",
                pk=item.pk
            )

    return render(
        request,
        "dashboard/deliverable_detail.html",
        {
            "item": item,
            "attachments": item.attachments.all(),
            "status_choices": ApplicationQuantifiableDeliverable.Status.choices,
            "is_admin": is_admin,
        },
    )


def validate_deliverable_file(uploaded_file):
    filename = uploaded_file.name.lower()
    extension = "." + filename.rsplit(".", 1)[-1] if "." in filename else ""

    if extension not in ALLOWED_EXTENSIONS:
        raise ValidationError(
            "Only PDF, DOC and DOCX files are allowed."
        )

    if uploaded_file.size > MAX_FILE_SIZE:
        raise ValidationError(
            "File size must not exceed 1 MB."
        )

    # Check actual file signature
    uploaded_file.seek(0)
    file_header = uploaded_file.read(8)
    uploaded_file.seek(0)

    if extension == ".pdf":
        if not file_header.startswith(b"%PDF-"):
            raise ValidationError("Invalid PDF file.")

    elif extension == ".doc":
        # Microsoft Word legacy DOC (OLE format)
        if file_header != bytes.fromhex("D0CF11E0A1B11AE1"):
            raise ValidationError("Invalid Word DOC file.")

    elif extension == ".docx":
        # DOCX must be a valid ZIP containing Word document XML
        try:
            with zipfile.ZipFile(uploaded_file) as zip_file:
                if "word/document.xml" not in zip_file.namelist():
                    raise ValidationError("Invalid Word DOCX file.")
        except zipfile.BadZipFile:
            raise ValidationError("Invalid Word DOCX file.")
        finally:
            uploaded_file.seek(0)

    uploaded_file.seek(0)

@login_required
def delete_deliverable_attachment(request, pk):

    if not (
        request.user.is_superuser
        or request.user.is_admin_role
    ):
        return HttpResponseForbidden("You are not authorized to delete attachments.")

    if request.method != "POST":
        return redirect("dashboard:applications")

    attachment = get_object_or_404(
        QuantifiableDeliverableAttachment,
        pk=pk
    )

    item_id = attachment.application_deliverable_id

    if attachment.file:
        attachment.file.delete(save=False)

    attachment.delete()

    messages.success(request, "Attachment deleted successfully.")

    return redirect("dashboard:deliverable_detail", pk=item_id)