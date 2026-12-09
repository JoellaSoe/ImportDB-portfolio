#!/usr/bin/env python3
import sys
import json
import dpd

def main():
    if len(sys.argv) < 2:
        print("Usage: python dpd_debug_tracking.py <trackingId>")
        sys.exit(1)

    tracking_id = sys.argv[1].strip()

    print(f"\n🔍 Checking DPD tracking for: {tracking_id}\n")

    # Load credentials
    try:
        dpd_credentials = dpd.load_credentials("dpd_credentials.json")
    except FileNotFoundError:
        print("❌ dpd_credentials.json not found")
        sys.exit(1)

    # Load / refresh token
    try:
        token = dpd.load_auth_token("dpd_auth.json")
    except Exception:
        token = None

    if not token or not dpd.is_token_valid(token):
        print("🔐 Getting new auth token...")
        auth_resp = dpd.get_dpd_auth_token(dpd_credentials)
        if not auth_resp:
            print("❌ Failed to authenticate with DPD")
            sys.exit(1)
        token = dpd.save_auth_token(auth_resp, "dpd_auth.json")

    # Resolve parcelLabelNumber
    pln = dpd.resolve_parcel_label_number(dpd_credentials, token, tracking_id)

    if not pln:
        print("⚠️ Could not resolve parcelLabelNumber, trying raw trackingId...")
        if tracking_id.isdigit():
            pln = tracking_id
        else:
            print("❌ Cannot proceed without parcelLabelNumber")
            sys.exit(1)

    print(f"📦 parcelLabelNumber: {pln}\n")

    # Get tracking data
    tracking_data = dpd.get_parcel_tracking_data(dpd_credentials, token, pln)

    if not tracking_data:
        print("❌ No tracking data returned")
        sys.exit(1)

    print("📄 FULL RAW RESPONSE:\n")
    print(json.dumps(tracking_data, indent=2))

    # Try to extract readable tracking events
    try:
        td = tracking_data.get("getTrackingDataResponse", tracking_data).get("trackingresult", {})
        statuses = td.get("statusInfo", []) or []

        print("\n📍 TRACKING EVENTS:\n")
        for s in statuses:
            date = s.get("date")
            time = s.get("time")
            status = s.get("status")
            loc = s.get("location", {})
            loc_text = loc.get("content") if isinstance(loc, dict) else str(loc)

            print(f"{date} {time} | {status} | {loc_text}")

    except Exception as e:
        print(f"\n⚠️ Could not parse tracking events: {e}")

    # UK detection check (same logic as your script)
    try:
        seen = dpd.tracking_seen_in_country(tracking_data, country_markers=("(GB)", "(UK)"))
        print(f"\n🇬🇧 Seen in UK (your current logic): {seen}")
    except Exception as e:
        print(f"\n⚠️ UK detection failed: {e}")


if __name__ == "__main__":
    main()
