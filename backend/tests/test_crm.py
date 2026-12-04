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



def test_outreach_reply_status_maps_to_expected_crm_stages():
    from routers.crm import resolve_outreach_stage

    stages = PIPELINES["leads"]
    assert resolve_outreach_stage(stages, "replied", "interested")["id"] == "qualified"
    assert resolve_outreach_stage(stages, "replied", "meeting_booked")["id"] == "qualified"
    assert resolve_outreach_stage(stages, "replied", "not_interested")["id"] == "disqualified"
    assert resolve_outreach_stage(stages, "replied", "out_of_office")["id"] == "nurture"
    assert resolve_outreach_stage(stages, "in_progress")["id"] == "working"
    assert resolve_outreach_stage(stages, "completed") is None


def test_outreach_status_mapping_supports_custom_pipeline_names():
    from routers.crm import resolve_outreach_stage

    custom = [{"id": "prospecting", "name": "Prospecting", "kind": "open"},
              {"id": "hot", "name": "Interested", "kind": "open"}]
    assert resolve_outreach_stage(custom, "replied", "interested")["id"] == "hot"
