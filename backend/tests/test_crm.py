from routers.crm import CRMSettings, PIPELINES, RESOURCES


def test_crm_has_separate_lead_and_sales_pipelines():
    assert PIPELINES["leads"][-1]["id"] == "disqualified"
    assert PIPELINES["deals"][-1]["kind"] == "lost"
    assert {stage["id"] for stage in PIPELINES["leads"]}.isdisjoint(
        {stage["id"] for stage in PIPELINES["deals"]}
    )


def test_crm_records_use_separate_collections():
    assert set(RESOURCES) == {"contacts", "companies", "leads", "deals", "tasks", "notes"}
    assert len(set(RESOURCES.values())) == len(RESOURCES)


def test_reply_sync_defaults_to_contact_and_activity_capture():
    settings = CRMSettings()
    assert settings.auto_create_contacts_from_replies is True
    assert settings.auto_log_email_activity is True
    assert settings.auto_create_tasks_for_positive_replies is False
