"""Restricted access to Amazon tax report requests and downloads."""

from datetime import date, datetime, timedelta, timezone
import gzip
import io
import logging

from flask import abort, flash, redirect, render_template, request, send_file, url_for
from flask_login import login_required
import requests

from amazon_web_client import amazon_api_na
from security import pii_access_required, redact_sensitive


REPORT_TYPE = "GET_AMAZON_FULFILLED_SHIPMENTS_DATA_TAX"


REPORT_MARKETPLACE_ID = "ATVPDKIKX0DER"


REPORTS_ENDPOINT = "reports/2021-06-30/reports"


def _tax_report_default_dates():
    first_of_this_month = date.today().replace(day=1)
    last_of_previous_month = first_of_this_month - timedelta(days=1)
    return last_of_previous_month.replace(day=1), last_of_previous_month


def _tax_report_timestamp(value, end_of_day=False):
    clock = datetime.max.time() if end_of_day else datetime.min.time()
    combined = datetime.combine(value, clock, tzinfo=timezone.utc)
    return combined.isoformat(timespec="seconds").replace("+00:00", "Z")


def _list_tax_reports():
    response = amazon_api_na.get(
        REPORTS_ENDPOINT,
        params={"reportTypes": REPORT_TYPE, "pageSize": 100},
    )
    reports = response.get("reports", []) if response else []
    return sorted(
        reports,
        key=lambda report: report.get("createdTime", ""),
        reverse=True,
    )


def _matching_tax_report(reports, start_date, end_date):
    preferred_statuses = ("DONE", "IN_PROGRESS", "IN_QUEUE")
    for status in preferred_statuses:
        for report in reports:
            if (
                report.get("processingStatus") == status
                and str(report.get("dataStartTime", ""))[:10] == start_date.isoformat()
                and str(report.get("dataEndTime", ""))[:10] == end_date.isoformat()
            ):
                return report
    return None


@login_required
@pii_access_required
def tax_reports():
    start_date, end_date = _tax_report_default_dates()
    reports = []
    api_error = None
    try:
        reports = _list_tax_reports()
    except requests.exceptions.RequestException as exc:
        api_error = str(exc)
        logging.exception("Unable to list US tax reports")

    return render_template(
        "tax_reports.html",
        reports=reports,
        api_error=api_error,
        default_start_date=start_date.isoformat(),
        default_end_date=end_date.isoformat(),
        has_active_reports=any(
            report.get("processingStatus") in {"IN_QUEUE", "IN_PROGRESS"}
            for report in reports
        ),
    )


@login_required
@pii_access_required
def request_tax_report():
    try:
        start_date = date.fromisoformat((request.form.get("start_date") or "").strip())
        end_date = date.fromisoformat((request.form.get("end_date") or "").strip())
    except ValueError:
        flash("Enter valid start and end dates.", "danger")
        return redirect(url_for("tax_reports"))

    if end_date < start_date:
        flash("The end date must be on or after the start date.", "danger")
        return redirect(url_for("tax_reports"))
    if end_date > date.today():
        flash("The report end date cannot be in the future.", "danger")
        return redirect(url_for("tax_reports"))
    if end_date - start_date > timedelta(days=31):
        flash("Amazon tax reports can cover at most one month.", "danger")
        return redirect(url_for("tax_reports"))

    try:
        existing = _matching_tax_report(
            _list_tax_reports(),
            start_date,
            end_date,
        )
        if existing:
            flash(
                f"Reusing report {existing['reportId']} ({existing['processingStatus']}).",
                "info",
            )
            return redirect(url_for("tax_reports"))

        create_body = {
            "reportType": REPORT_TYPE,
            "marketplaceIds": [REPORT_MARKETPLACE_ID],
            "dataStartTime": _tax_report_timestamp(start_date),
            "dataEndTime": _tax_report_timestamp(end_date, end_of_day=True),
        }
        logging.info("Tax report createReport request: body=%s", create_body)
        create_response = amazon_api_na.post(
            REPORTS_ENDPOINT,
            json_data=create_body,
        )
        logging.info(
            "Tax report createReport response: body=%s",
            redact_sensitive(create_response),
        )
        report_id = create_response.get("reportId") if create_response else None
        if not report_id:
            raise ValueError("Amazon did not return a reportId")
        flash(f"Requested report {report_id}.", "success")
    except (requests.exceptions.RequestException, ValueError) as exc:
        logging.exception("Unable to request US tax report")
        flash(f"Amazon could not create the report: {exc}", "danger")

    return redirect(url_for("tax_reports"))


@login_required
@pii_access_required
def download_tax_report(report_id):
    if not report_id.isdigit():
        abort(404)

    try:
        report = amazon_api_na.get(f"{REPORTS_ENDPOINT}/{report_id}")
        logging.info(
            "Tax report getReport response: report_id=%s body=%s",
            report_id,
            redact_sensitive(report),
        )
        if (
            not report
            or report.get("reportType") != REPORT_TYPE
            or REPORT_MARKETPLACE_ID not in report.get("marketplaceIds", [])
        ):
            abort(404)
        if report.get("processingStatus") != "DONE":
            flash(
                f"Report {report_id} is currently {report.get('processingStatus', 'unavailable')}.",
                "info",
            )
            return redirect(url_for("tax_reports"))

        report_document_id = report.get("reportDocumentId")
        if not report_document_id:
            raise ValueError("Completed report has no reportDocumentId")

        # getReportDocument is the restricted operation; create an exact-path RDT.
        document_path = f"/reports/2021-06-30/documents/{report_document_id}"
        restricted_data_token = amazon_api_na.create_report_document_rdt(document_path)
        document = amazon_api_na.get_report_document_with_rdt(
            document_path,
            restricted_data_token,
        )
        download_url = document.get("url")
        if not download_url:
            raise ValueError("Amazon did not return a report download URL")

        download_response = requests.get(download_url, timeout=60)
        logging.info(
            "Tax report presigned download response: status=%s content_type=%s content_length=%s",
            download_response.status_code,
            download_response.headers.get("Content-Type", "unavailable"),
            download_response.headers.get("Content-Length", "unavailable"),
        )
        download_response.raise_for_status()
        payload = download_response.content
        if document.get("compressionAlgorithm") == "GZIP" or payload[:2] == b"\x1f\x8b":
            payload = gzip.decompress(payload)

        fileobj = io.BytesIO(payload)
        fileobj.seek(0)
        response = send_file(
            fileobj,
            mimetype="text/tab-separated-values",
            as_attachment=True,
            download_name=f"US_SALES_TAX_{report_id}.tsv",
        )
        response.headers["Cache-Control"] = "no-store"
        response.headers["Pragma"] = "no-cache"
        return response
    except (requests.exceptions.RequestException, ValueError, gzip.BadGzipFile) as exc:
        logging.exception("Unable to download US tax report %s", report_id)
        flash(f"Amazon could not download report {report_id}: {exc}", "danger")
        return redirect(url_for("tax_reports"))
