from issue_diagnosis import (
    DiagnosisFinding,
    IssueDiagnosisResult,
    MarketplaceDiagnosis,
    candidate_marketplace_ids,
    db_config_from_env,
    diagnosis_as_text,
    diagnosis_as_timeline_comment,
    ensure_marketplace_coverage,
    issue_is_untouched,
    start_fresh_transaction,
)


def test_issue_is_untouched_requires_new_unassigned_and_no_human_activity():
    untouched = {
        "status": "new",
        "assigned_to": None,
        "claimed_by": None,
    }
    assert issue_is_untouched(untouched, 0, 0)
    assert not issue_is_untouched({**untouched, "status": "in_progress"}, 0, 0)
    assert not issue_is_untouched({**untouched, "assigned_to": 13}, 0, 0)
    assert not issue_is_untouched({**untouched, "claimed_by": 13}, 0, 0)
    assert not issue_is_untouched(untouched, 1, 0)
    assert not issue_is_untouched(untouched, 0, 1)


def test_database_config_forces_packaged_pure_python_authentication(monkeypatch):
    monkeypatch.setenv("DB_HOST", "database.example")
    monkeypatch.setenv("DB_USER", "worker")
    monkeypatch.setenv("DB_PASSWORD", "secret")
    monkeypatch.setenv("DB_NAME", "inventory")

    assert db_config_from_env()["use_pure"] is True


def test_fresh_transaction_closes_implicit_read_transaction_first():
    class Connection:
        in_transaction = True

        def __init__(self):
            self.calls = []

        def commit(self):
            self.calls.append("commit")
            self.in_transaction = False

        def start_transaction(self):
            self.calls.append("start")
            self.in_transaction = True

    connection = Connection()
    start_fresh_transaction(connection)
    assert connection.calls == ["commit", "start"]


def test_candidate_marketplaces_prioritize_selected_and_observed_scope():
    issue = {
        "title": "Listing inactive in CA and US",
        "description": "Please investigate Europe too.",
        "next_action": "",
    }
    result = candidate_marketplace_ids(
        issue,
        selected_ids=["A1F83G8C2ARO7P"],
        catalog_ids=["A1PA6795UKMFR9"],
        sku_ids=[],
        limit=8,
    )
    assert result[0] == "A1F83G8C2ARO7P"
    assert "A2EUQ1WTGCTBG2" in result[:4]
    assert "ATVPDKIKX0DER" in result[:4]
    assert "A1PA6795UKMFR9" in result


def test_candidate_marketplaces_have_safe_defaults():
    result = candidate_marketplace_ids({}, [], [], [], limit=8)
    assert result == [
        "A1PA6795UKMFR9",
        "A1F83G8C2ARO7P",
        "ATVPDKIKX0DER",
    ]


def test_diagnosis_text_preserves_evidence_and_next_action():
    result = IssueDiagnosisResult(
        observed_problem="Images appear poor.",
        diagnosis_summary="The DE main image has a grey background.",
        intents=["image_improvement"],
        findings=[
            DiagnosisFinding(
                category="main_image_background",
                marketplace_codes=["DE"],
                evidence="The current MAIN image background is visibly grey.",
                impact="The image is less consumer-friendly.",
                confidence="high",
            )
        ],
        recommended_next_action="Prepare a white-background replacement preview.",
        clarification_questions=[],
        suggested_priority=2,
        confidence="high",
        sufficient_to_start_fix=True,
    )
    text = diagnosis_as_text(result)
    assert "The DE main image has a grey background." in text
    assert "main_image_background [DE]" in text
    assert "Prepare a white-background replacement preview." in text


def test_marketplace_coverage_fills_missing_ai_marketplace_from_browser_evidence():
    result = IssueDiagnosisResult(
        observed_problem="Listing inactive.",
        diagnosis_summary="GPSR requirements were found.",
        intents=["compliance"],
        findings=[],
        marketplace_results=[],
        recommended_next_action="Provide the missing GPSR information.",
        clarification_questions=[],
        suggested_priority=3,
        confidence="high",
        sufficient_to_start_fix=True,
    )
    evidence = {
        "browser_observations": [
            {
                "marketplace": {"code": "ES", "country": "Spain"},
                "asin": "B0TEST0009",
                "seller_central": {
                    "search_submitted": True,
                    "visible_text": "Listing status: Inactive",
                    "diagnostic_exploration": {"steps": [{"step": 1}]},
                    "normalized_gpsr_requirements": [
                        {
                            "type": "manufacturer_contact_details",
                            "evidence": "must provide manufacturer information",
                        },
                        {
                            "type": "warning_and_safety_information",
                            "evidence": "must provide warning and safety information",
                        },
                    ],
                },
                "customer_page": {
                    "url": "https://www.amazon.es/dp/B0TEST0009",
                    "title": "Disney toy",
                },
                "errors": [],
            }
        ]
    }
    covered = ensure_marketplace_coverage(result, evidence)
    assert [item.marketplace_code for item in covered.marketplace_results] == ["ES"]
    assert covered.marketplace_results[0].affected_by_issue == "yes"
    assert covered.marketplace_results[0].requirements == [
        "manufacturer_contact_details",
        "warning_and_safety_information",
    ]


def test_timeline_comment_documents_each_marketplace_and_read_only_boundary():
    result = IssueDiagnosisResult(
        observed_problem="Listing inactive.",
        diagnosis_summary="Spain has two GPSR requirements.",
        intents=["compliance"],
        findings=[],
        marketplace_results=[
            MarketplaceDiagnosis(
                marketplace_code="ES",
                marketplace_country="Spain",
                asin="B0TEST0009",
                seller_central_status="inactive",
                customer_page_status="live",
                affected_by_issue="yes",
                requirements=[
                    "manufacturer_contact_details",
                    "warning_and_safety_information",
                ],
                problem_summary="Two violation cards were exposed.",
                evidence="Manufacturer information and warning information are required.",
                checks_performed=[
                    "Searched Manage All Inventory for the ASIN",
                    "Opened the customer-facing product page",
                ],
            )
        ],
        recommended_next_action="Prepare both GPSR submissions.",
        clarification_questions=[],
        suggested_priority=3,
        confidence="high",
        sufficient_to_start_fix=True,
    )
    comment = diagnosis_as_timeline_comment(result)
    assert "ES (Spain) — YES" in comment
    assert "manufacturer contact details" in comment
    assert "warning and safety information" in comment
    assert "No Amazon listing, offer, inventory, or compliance data was changed." in comment
