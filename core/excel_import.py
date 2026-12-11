import datetime
import re

import pandas as pd
from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from django.db import DataError, IntegrityError, transaction

from core.models import (Applicant,Application,TACMeeting,SupportOption,ApplicationSupport,KnowledgePartner,
    KnowledgePartnerAssignment,)

COLUMN_ALIASES = {
    "applicant_type": "affiliation_type",
    "company_institute_name": "affiliation_name",
    "category": "medtech_type",
    "sub_category": "medtech_subtype",
    "test_license": "test_license_received",
    "summary_of_the_technology": "summary_technology",
    "tac": "tac_ref_no",
    "final_response": "final_tac_response",
}

COLUMN_LABELS = {
    "reference_no": "Reference No",
    "applicant_name": "Applicant Name",
    "medtech_type": "Category",
    "technology_name": "Technology Name",
    "date_received": "Date Received",
    "tac_meeting_date": "TAC Meeting Date",
    "closure_date": "Closure Date",
    "tentative_date": "Tentative Date",
    "innovation_stage": "Innovation Stage",
    "recommended_support": "Recommended Support",
    "knowledge_partners": "Knowledge Partners",
}

REQUIRED_COLUMNS = ["reference_no", "applicant_name", "medtech_type", "technology_name"]

DATE_COLUMNS = ["date_received", "tac_meeting_date", "closure_date","tentative_date"]

def _normalise(col):
    """'Reference No *' -> 'reference_no', 'Category' -> 'medtech_type'."""
    col = str(col).strip().lower()
    col = re.sub(r"[^a-z0-9]+", "_", col)
    col = col.strip("_")
    if col in COLUMN_ALIASES:
        col = COLUMN_ALIASES[col]
    return col


def _is_empty(value):
    if value is None:
        return True
    try:
        return bool(pd.isna(value))
    except (TypeError, ValueError):
        return False


def _fix_broken_characters(text):
    if "â€" not in text and "Â" not in text:
        return text
    try:
        return text.encode("cp1252").decode("utf-8")
    except (UnicodeEncodeError, UnicodeDecodeError):
        return text


def _clean_str(value):
    if _is_empty(value):
        return ""
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    text = str(value).replace("\xa0", " ").strip()
    return _fix_broken_characters(text)


def _simple(value):
    text = _clean_str(value).lower()
    return re.sub(r"[^a-z0-9]", "", text)


def _short(value, size=40):
    text = " ".join(_clean_str(value).split())
    if len(text) > size:
        text = text[:size - 3] + "..."
    return text


def _first_email(value):
    text = _clean_str(value)
    if text == "":
        return ""
    parts = re.split(r"[,;/\s]+", text)
    return parts[0]


def _phone(value):
    parts = re.split(r"[\s,;/]+", _clean_str(value))
    numbers = []
    for p in parts:
        if p != "":
            numbers.append(p)
    return ", ".join(numbers)


def _yes_no(value):
    value = _simple(value)
    if value.startswith("y") or value == "true" or value == "1":
        return True
    if value.startswith("n") or value == "false" or value == "0":
        return False
    return None

def _parse_date(value):
    if _is_empty(value):
        return None

    if isinstance(value, (datetime.datetime, pd.Timestamp)):
        return value.date()
    if isinstance(value, datetime.date):
        return value

    found = re.findall(r"\d{1,2}\D{1,2}\d{1,2}\D{1,2}\d{2,4}", _clean_str(value))
    if len(found) == 0:
        return None

    pieces = re.split(r"\D+", found[-1])
    day = pieces[0]
    month = pieces[1]
    year = pieces[2]
    text = day + "/" + month + "/" + year

    for fmt in ["%d/%m/%Y", "%d/%m/%y"]:
        try:
            return datetime.datetime.strptime(text, fmt).date()
        except ValueError:
            pass
    return None

def _match_choice(choices, value):
    cell = _simple(value)
    if cell == "":
        return None
    for choice_value, label in choices.choices:
        if cell == _simple(choice_value) or cell == _simple(label):
            return choice_value
    return None


def _map_affiliation_type(value):
    value = _simple(value)
    mapping = {
        "individual": "individual",
        "institute": "institute",
        "company": "company",
        "startup": "startup",
    }

    return mapping.get(value, "")

def _map_gender(value):
    value = _simple(value)

    if value in ["male", "male"]:
        return Applicant.Gender.male

    if value in ["female", "female"]:
        return Applicant.Gender.female

    return Applicant.Gender.UNKNOWN


def _map_risk_class(value):
    value = _simple(value)
    for letter in ["a", "b", "c", "d"]:
        if value.startswith("class" + letter) or value == letter:
            return letter.upper()
    return Application.RiskClass.UNKNOWN


def _map_device_category(value):
    found = _match_choice(Application.DeviceCategory, value)
    if found:
        return found
    value = _simple(value)
    if "investigational" in value:
        return Application.DeviceCategory.INVESTIGATIONAL
    if "predicate" in value:
        return Application.DeviceCategory.PREDICATE
    return ""


def _map_innovation_stage(value):
    found = _match_choice(Application.InnovationStage, value)
    if found:
        return found
    S = Application.InnovationStage
    value = _simple(value)
    if "conceptdevelopment" in value:
        return S.CONCEPT_DEV
    if "conceptproved" in value:
        return S.CONCEPT_PROVED
    if "benchtesting" in value:
        return S.BENCH_TESTING
    if "clinicaltesting" in value:
        return S.CLINICAL_TESTING
    if "clinicalinvestigation" in value or "performanceevaluation" in value:
        return S.CLINICAL_INVESTIGATION
    return ""


def _is_known_category(value):
    if _match_choice(Application.MedTechType, value):
        return True
    text = _simple(value)
    for word in ["device", "assistive", "vaccine", "therapeutic", "diagnostic", "invitro", "ivd"]:
        if word in text:
            return True
    return False


def _map_medtech_type(value):
    found = _match_choice(Application.MedTechType, value)
    if found:
        return found
    value = _simple(value)
    if "vaccine" in value or "therapeutic" in value:
        return Application.MedTechType.MMVT
    if "diagnostic" in value or "invitro" in value or "ivd" in value:
        return Application.MedTechType.MMAT
    return Application.MedTechType.MMDD


def _map_medtech_subtype(value):
    if _clean_str(value) == "":
        return Application.MedTechSubCategoryType.UNKNOWN
    found = _match_choice(Application.MedTechSubCategoryType, value)
    if found:
        return found
    raise ValueError(
        "'Sub Category' value '" + _clean_str(value) + "' is not valid. "
        "Use one of: Device, Assistive, Diagnostics, Vaccine, Therapeutics, "
        "Not Known (or MM-1 to MM-5)."
    )


def _map_support_category(value):
    found = _match_choice(Application.SupportCategory, value)
    if found:
        return found
    value = _simple(value)
    if "advis" in value:
        return Application.SupportCategory.ADVISORY
    if "hand" in value:
        return Application.SupportCategory.HANDHOLDING
    return ""


def _decide_status(row, existing, closure_date):
    S = Application.ApplicationStatus
    if closure_date:
        return S.CLOSED

    found = _match_choice(S, row.get("status"))
    if found:
        return found

    text = _simple(row.get("status"))
    if text == "completed" or text == "complete" or text == "done":
        return S.COMPLTED
    if text == "closed":
        return S.CLOSED
    if text == "inprogress" or text == "ongoing" or text == "open":
        return S.IN_PROGRESS

    if existing:
        return existing.status
    return S.IN_PROGRESS


def _get_or_update_applicant(row, user=None):
    name = _clean_str(row.get("applicant_name"))
    if name == "":
        name = "Unknown Applicant"

    data = {
        "innovator_name": _clean_str(row.get("innovator_name"))[:200],
        "affiliation_type": _map_affiliation_type(row.get("affiliation_type")),
        "affiliation_name": _clean_str(row.get("affiliation_name"))[:255],
        "email": _first_email(row.get("email")),
        "contact_number": _phone(row.get("contact_number"))[:50],
        "address": _clean_str(row.get("address")),
        "city": _clean_str(row.get("city"))[:255],
        "state": _clean_str(row.get("state"))[:255],
        "gender": _map_gender(row.get("gender")),
    }

    applicant = Applicant.objects.filter(name__iexact=name).first()
    if applicant is None:
        applicant = Applicant.objects.create(name=name[:200], created_by=user, **data)
        return applicant

    for field, value in data.items():
        if field == "gender":
            if _clean_str(row.get("gender")) != "":
                setattr(applicant, field, value)

        elif value != "" and value is not None:
            setattr(applicant, field, value)
    applicant.save()
    return applicant


def _application_values(row, applicant, status, closure_date,tentative_date, warnings):
    medtech_type = _map_medtech_type(row.get("medtech_type"))
    medtech_subtype = _map_medtech_subtype(row.get("medtech_subtype"))
    use_environment = _clean_str(row.get("use_environment")).replace("_", "/")

    values = {
        "applicant": applicant,
        "date_received": _parse_date(row.get("date_received")),

        "medtech_type": medtech_type,
        "medtech_subtype": medtech_subtype,
        "technology_name": _clean_str(row.get("technology_name"))[:255],
        "intended_use_statement": _clean_str(row.get("intended_use_statement")),
        "use_environment": use_environment[:255],
        "target_population": _clean_str(row.get("target_population")),
        "area_of_application": _clean_str(row.get("area_of_application")),
        "risk_classification": _map_risk_class(row.get("risk_classification")),
        "device_category": _map_device_category(row.get("device_category")),
        "innovation_stage": _map_innovation_stage(row.get("innovation_stage")),
        "summary_Technology": _clean_str(row.get("summary_technology")),

        "support_type_requested": _clean_str(row.get("support_type_requested"))[:255],
        "support_category": _map_support_category(row.get("support_category")),

        "test_license_received": _yes_no(row.get("test_license_received")),
        "query_text": _clean_str(row.get("query_text")),

        "status": status,
        "closure_date": closure_date,
        "tentative_date":tentative_date,
        "reason_for_closure": _clean_str(row.get("reason_for_closure")),
    }
    return values


def _save_tac_meeting(row, application, user=None):

    ref_no = _clean_str(row.get("tac_ref_no"))[:50]
    meeting_date = _parse_date(row.get("tac_meeting_date"))

    final_response = _clean_str(row.get("final_tac_response"))
    action_taken = _clean_str(row.get("action_taken"))

    if not any([ref_no, meeting_date, final_response, action_taken]):
        return

    data = {}

    if ref_no:
        data["meeting_ref_no"] = ref_no

    if meeting_date:
        data["meeting_date"] = meeting_date

    if final_response:
        data["final_tac_response"] = final_response

    if action_taken:
        data["action_taken"] = action_taken

    tac = TACMeeting.objects.filter(
        application=application
    ).order_by("id").first()

    if tac:
        for field, value in data.items():
            setattr(tac, field, value)

        tac.save()
    else:
        tac = TACMeeting.objects.create(
            application=application,
            **data
        )

        if user:
            tac.created_by = user
            tac.save(update_fields=["created_by"])


def _save_application_supports(row, application):

    raw_supports = _clean_str(row.get("recommended_support"))

    support_names = [
        name.strip()
        for name in raw_supports.split(",")
        if name.strip()
    ]

    support_names = list(dict.fromkeys(support_names))

    support_objects = []

    for support_name in support_names:

        support_option = SupportOption.objects.filter(
            name__iexact=support_name
        ).first()

        if not support_option:
            raise ValueError(
                f"Recommended Support '{support_name}' does not exist "
                f"in SupportOption. Please add it in Django Admin first."
            )

        if not support_option.is_active:
            raise ValueError(
                f"Recommended Support '{support_name}' is inactive."
            )

        support_objects.append(support_option)

    ApplicationSupport.objects.filter(
        application=application
    ).exclude(
        support_option__in=support_objects
    ).delete()

    for support_option in support_objects:

        ApplicationSupport.objects.get_or_create(
            application=application,
            support_option=support_option,
            defaults={
                "status": ApplicationSupport.Status.PENDING
            }
        )


def _save_knowledge_partners(row, application):

    raw_partners = _clean_str(row.get("knowledge_partners"))

    if not raw_partners:
        return

    partner_names = [
        name.strip()
        for name in raw_partners.split(",")
        if name.strip()
    ]

    # Remove duplicate names
    partner_names = list(dict.fromkeys(partner_names))

    for partner_name in partner_names:

        partner = KnowledgePartner.objects.filter(
            short_code__iexact=partner_name
        ).first()

        if not partner:
            partner = KnowledgePartner.objects.filter(
                name__iexact=partner_name
            ).first()

        if not partner:
            raise ValueError(
                f"Knowledge Partner '{partner_name}' does not exist. "
                f"Please add it in Django Admin first."
            )

        if not partner.is_active:
            raise ValueError(
                f"Knowledge Partner '{partner_name}' is inactive."
            )

        KnowledgePartnerAssignment.objects.get_or_create(
            application_knowledge_partner=application,
            partner=partner,
            trl_stage=None,
        )



def _row_label(excel_row_num, row):
    label = "Row " + str(excel_row_num)

    ref = _clean_str(row.get("reference_no"))
    if ref == "":
        label = label + " | Reference No: (empty)"
    else:
        label = label + " | " + ref

    if _clean_str(row.get("applicant_name")) != "":
        label = label + " | Applicant: " + _short(row.get("applicant_name"), 30)

    if _clean_str(row.get("technology_name")) != "":
        label = label + " | Technology: " + _short(row.get("technology_name"))

    return label


def _explain_exception(e):
    text = str(e)
    if isinstance(e, ValueError):
        return text                                 
    if isinstance(e, IntegrityError):
        return ("Could not save because a required value is missing or a value that "
                "must be unique is already used. Details: " + text)
    if isinstance(e, DataError):
        return ("A value is too long or has the wrong type for the database. "
                "Check the long text / number columns in this row. Details: " + text)
    if isinstance(e, ValidationError):
        return "Invalid value: " + "; ".join(e.messages)
    return "Unexpected error (" + type(e).__name__ + "): " + text


def _check_row(row, warnings):
    for col in DATE_COLUMNS:
        value = row.get(col)
        if _clean_str(value) != "" and _parse_date(value) is None:
            warnings.append("'" + COLUMN_LABELS[col] + "' has '" + _short(value, 25) +
                            "', which is not a date. Left blank. "
                            "Use DD/MM/YYYY, e.g. 26/12/2023.")

    email = _first_email(row.get("email"))
    if email != "":
        try:
            validate_email(email)
        except ValidationError:
            warnings.append("'Email' has '" + _short(row.get("email"), 40) +
                            "', which is not a valid email address (example: name@gmail.com). "
                            "Saved as it is; please correct it.")

    category = row.get("medtech_type")
    if not _is_known_category(category):
        warnings.append("'Category' value '" + _short(category, 30) + "' is not recognised, "
                        "saved as 'Device & Assistive Technologies'. "
                        "Use MM-DD, MM-VT or MM-AT.")

    risk = row.get("risk_classification")
    risk_text = _simple(risk)
    if risk_text != "" and risk_text != "notknown" and risk_text != "unknown":
        if _map_risk_class(risk) == Application.RiskClass.UNKNOWN:
            warnings.append("'Risk Classification' value '" + _short(risk, 30) +
                            "' is not recognised, saved as 'Not Known'. "
                            "Use Class A, Class B, Class C or Class D.")


    for col in ["innovation_stage"]:
        value = row.get(col)
        if _clean_str(value) != "" and _map_innovation_stage(value) == "":
            warnings.append("'" + COLUMN_LABELS[col] + "' value '" + _short(value, 30) +
                            "' is not recognised, left blank.")


def _is_empty_row(row):
    for col in ["reference_no", "applicant_name", "technology_name"]:
        if _clean_str(row.get(col)) != "":
            return False
    return True


def import_master_excel(file_obj, user=None):
    created_count = 0
    updated_count = 0
    errors = []
    warnings_all = []
    empty_rows = []

    df = pd.read_excel(file_obj, sheet_name=0)
    new_columns = []
    for col in df.columns:
        new_columns.append(_normalise(col))
    df.columns = new_columns
    df = df.dropna(how="all")

    missing_columns = []
    for col in REQUIRED_COLUMNS:
        if col not in df.columns:
            missing_columns.append(COLUMN_LABELS[col])
    if len(missing_columns) > 0:
        errors.append("The Excel file is missing these required columns: " +
                      ", ".join(missing_columns) + ". Check that you uploaded the right "
                      "template and that row 1 has the column headers.")
        return {"created": 0, "updated": 0, "errors": errors, "warnings": []}

    for i, row in df.iterrows():
        excel_row_num = i + 2

        if _is_empty_row(row):
            empty_rows.append(excel_row_num)
            continue

        label = _row_label(excel_row_num, row)

        missing_values = []
        for col in REQUIRED_COLUMNS:
            if _clean_str(row.get(col)) == "":
                missing_values.append(COLUMN_LABELS[col])
        if len(missing_values) == 1:
            errors.append(label + " — Not saved: " + missing_values[0] +
                          " is empty. Fill in this column and import again.")
            continue
        if len(missing_values) > 1:
            errors.append(label + " — Not saved: " + ", ".join(missing_values) +
                          " are empty. Fill in these columns and import again.")
            continue

        try:
            with transaction.atomic():
                reference_no = _clean_str(row.get("reference_no"))
                if len(reference_no) > 50:
                    raise ValueError("'Reference No' is " + str(len(reference_no)) +
                                     " characters long; the maximum is 50.")

                warnings = []
                _check_row(row, warnings)

                applicant = _get_or_update_applicant(row, user)

                existing = Application.objects.filter(reference_no=reference_no).first()
                closure_date = _parse_date(row.get("closure_date"))
                tentative_date = _parse_date(row.get("tentative_date"))
                status = _decide_status(row, existing, closure_date)

                defaults = _application_values(row, applicant, status, closure_date,tentative_date, warnings)

                obj, was_created = Application.objects.update_or_create(
                reference_no=reference_no,
                defaults={
                    **defaults,
                     **({"created_by": user} if user else {}),
                    },
                )

                if was_created:
                    created_count += 1
                else:
                    updated_count += 1

                _save_tac_meeting(row, obj, user)
                # Import Recommended Support
                if "recommended_support" in df.columns:
                    _save_application_supports(row, obj)

                if "knowledge_partners" in df.columns:
                    _save_knowledge_partners(row, obj)    

                for w in warnings:
                    warnings_all.append(label + " — " + w)

        except Exception as e:
            # Nothing from this row is saved (transaction is rolled back)
            errors.append(label + " — Not saved: " + _explain_exception(e))

    if len(empty_rows) > 0:
        warnings_all.append(str(len(empty_rows)) + " rows had no Reference No, Applicant or "
                            "Technology and were skipped (rows " + str(empty_rows[0]) +
                            "-" + str(empty_rows[-1]) + ").")

    return {
        "created": created_count,
        "updated": updated_count,
        "errors": errors,
        "warnings": warnings_all,
    }