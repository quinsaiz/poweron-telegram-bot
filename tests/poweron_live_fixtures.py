from datetime import date

LIVE_EVENT_DATE = date(2026, 4, 10)
LIVE_DATE_GRAPH = "2026-04-10T00:00:00Z"
LIVE_EVENT_ID = 42
LIVE_GROUP = "2.2"

# Recorded from GET /api/a_gpv_g on 2026-12-11 for cityId=21005. The city
# endpoint now resolves the authoritative subgroup instead of its base group.
LIVE_SUBGROUP_EVENT_DATE = date(2026, 12, 11)
LIVE_SUBGROUP_DATE_GRAPH = "2026-12-11T00:00:00Z"
LIVE_SUBGROUP_EVENT_ID = 68
LIVE_SUBGROUP = "4.2#Пд"


def live_half_hour_times() -> dict[str, str]:
    statuses = ("0", "1", "10")
    return {
        f"{minutes // 60:02}:{minutes % 60:02}": statuses[index % len(statuses)]
        for index, minutes in enumerate(range(0, 24 * 60, 30))
    }


def live_subgroup_times() -> dict[str, str]:
    times = {f"{minutes // 60:02}:{minutes % 60:02}": "0" for minutes in range(0, 24 * 60, 30)}
    times.update(
        {
            "14:30": "10",
            "15:00": "1",
            "15:30": "1",
            "16:00": "1",
            "16:30": "1",
            "17:00": "1",
            "17:30": "1",
            "18:00": "1",
            "18:30": "1",
            "19:00": "10",
        }
    )
    return times


def live_subgroup_collection() -> dict[str, object]:
    return {
        "@context": "/api/contexts/ActualGpvGraph",
        "@id": "/api/actual_gpv_graphs/custom",
        "@type": "hydra:Collection",
        "hydra:totalItems": 1,
        "hydra:member": [
            {
                "@id": f"/api/actual_gpv_graphs/{LIVE_SUBGROUP_EVENT_ID}",
                "@type": "ActualGpvGraph",
                "id": LIVE_SUBGROUP_EVENT_ID,
                "dateGraph": LIVE_SUBGROUP_DATE_GRAPH,
                "dateCreate": "2026-12-11T14:58:11Z",
                "dataJson": {LIVE_SUBGROUP: {"times": live_subgroup_times()}},
            }
        ],
    }


def live_subgroup_building_groups() -> dict[str, object]:
    return {"buildingGroups": [{"chergGpv": LIVE_SUBGROUP}]}


def live_collection() -> dict[str, object]:
    return {
        "@context": "/api/contexts/ActualGpvGraph",
        "@id": "/api/actual_gpv_graphs/custom",
        "@type": "hydra:Collection",
        "hydra:totalItems": 1,
        "hydra:member": [
            {
                "@id": f"/api/actual_gpv_graphs/{LIVE_EVENT_ID}",
                "@type": "ActualGpvGraph",
                "id": LIVE_EVENT_ID,
                "dateGraph": LIVE_DATE_GRAPH,
                "dateCreate": "2026-04-09T16:00:00Z",
                "dataJson": {LIVE_GROUP: {"times": live_half_hour_times()}},
            }
        ],
    }


def live_empty_collection() -> dict[str, object]:
    return {
        "@context": "/api/contexts/ActualGpvGraph",
        "@id": "/api/actual_gpv_graphs/custom",
        "@type": "hydra:Collection",
        "hydra:totalItems": 0,
        "hydra:member": None,
    }
