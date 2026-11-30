"""Validation for SDK-owned media settings; no local permission defaults."""

import uuid

PROTOCOL_VERSION = "MEDIA_PRIVACY_V1"
SETTINGS = ("aiImprovementEnabled", "remoteMonitoringEnabled")
AI_IMAGE_UPLOAD_POLICY = "TRAINING_REQUIRED"


def privacy_snapshot(response):
    if not isinstance(response, dict):
        return None
    value = response.get("result", response)
    if not isinstance(value, dict) or value.get("protocolVersion") != PROTOCOL_VERSION:
        return None
    if type(value.get("revision")) is not int or value["revision"] < 0:
        return None
    if any(type(value.get(key)) is not bool for key in SETTINGS):
        return None
    try:
        uuid.UUID(value["privacyInstanceId"])
    except (KeyError, TypeError, ValueError, AttributeError):
        return None
    if not isinstance(value.get("consentTextVersion"), str) or not value["consentTextVersion"]:
        return None
    return dict(value)


def training_available(snapshot):
    if not snapshot or snapshot.get("trainingAvailable") is not True:
        return False
    notice = snapshot.get("trainingNotice")
    if not isinstance(notice, dict):
        return False
    if notice.get("version") != snapshot.get("consentTextVersion"):
        return False
    if type(notice.get("retentionDays")) is not int or notice["retentionDays"] <= 0:
        return False
    return all(
        isinstance(notice.get(key), str) and bool(notice[key].strip())
        for key in ("controllerName", "storageRegion", "deletionInstructions")
    )


def video_only_monitoring_available(snapshot):
    return bool(snapshot and snapshot.get("aiImageUploadPolicy") == AI_IMAGE_UPLOAD_POLICY)


def app_photo_access_notice():
    return _("On this printer software, new incident photos are available in the app only when "
             "both AI improvement and remote live view are enabled.")


def privacy_terms(snapshot):
    """Read-only camera disclosures, including verified details from this printer."""
    snapshot = privacy_snapshot(snapshot)
    video_only = video_only_monitoring_available(snapshot)
    if video_only:
        access = _("Allow authorized accounts to view live video from this printer through MINGDA services. "
                   "This setting does not enable AI image saving or uploads, or authorize AI training. "
                   "You can turn it off at any time without affecting local AI detection.")
    else:
        access = _("Authorized accounts can view live video from this printer in the MINGDA3D app. "
                   "Remote monitoring does not authorize AI training. You can turn it off at any time.")
    sharing = _("With your consent, MINGDA will upload selected print images and detection results to "
                "train, evaluate and improve print defect detection models. Images may contain your "
                "printed models and their surroundings.")
    if video_only:
        sharing += "\n\n" + app_photo_access_notice()
    choice = _("You can leave at any time. Declining or leaving does not affect local AI detection "
               "or remote monitoring.")
    if video_only:
        choice += "\n\n" + _("When this plan is off, new AI evidence images are neither saved nor "
                             "uploaded, even when remote monitoring is on.")
    sections = [
        (_("Remote Monitoring"), access),
        (_("Participate in AI Improvement"), sharing),
        (_("Your choice"), choice),
    ]
    if snapshot is not None and not video_only:
        warning = _("Update the SDK to separate remote video from AI image saving and uploads. "
                    "You can still turn off existing permissions.")
        sections.append(("", warning))
    if snapshot is not None:
        sections.append(("", _("Terms version: {version}").format(version=snapshot["consentTextVersion"])))
    return sections


def setting_request(snapshot, key, enabled, consent=False):
    """Build a CAS request from the exact snapshot shown to the user."""
    if privacy_snapshot(snapshot) is None or key not in SETTINGS or type(enabled) is not bool:
        raise ValueError("Invalid media privacy change")
    if enabled and not consent:
        raise ValueError("Consent required")
    if key == "remoteMonitoringEnabled" and enabled and not video_only_monitoring_available(snapshot):
        raise ValueError("SDK update required for video-only remote monitoring")
    if key == "aiImprovementEnabled" and enabled and not training_available(snapshot):
        raise ValueError("Training notice unavailable")
    body = {
        "protocolVersion": PROTOCOL_VERSION,
        "privacyInstanceId": snapshot["privacyInstanceId"],
        "baseRevision": snapshot["revision"],
        key: enabled,
    }
    if enabled:
        body.update(consentAccepted=True, consentTextVersion=snapshot["consentTextVersion"])
    return body
