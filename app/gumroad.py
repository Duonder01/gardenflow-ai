import os
import httpx


async def verify_gumroad_license(license_key: str) -> dict:
    """
    Verify a Gumroad license key if GUMROAD_PRODUCT_ID is configured.
    If GUMROAD_PRODUCT_ID is not set (private/internal use), returns valid=True.
    """
    product_id = os.getenv("GUMROAD_PRODUCT_ID", "").strip()
    if not product_id:
        return {"valid": True, "mode": "internal", "message": "Private mode (Gumroad licensing disabled)."}

    if not license_key.strip():
        return {"valid": False, "mode": "gumroad", "message": "License key is required."}

    async with httpx.AsyncClient(timeout=10.0) as client:
        resp = await client.post(
            "https://api.gumroad.com/v2/licenses/verify",
            data={
                "product_id": product_id,
                "license_key": license_key.strip(),
                "increment_uses_count": "false",
            },
        )
        data = resp.json()
        if resp.status_code == 200 and data.get("success") and not data.get("purchase", {}).get("refunded"):
            return {"valid": True, "mode": "gumroad", "purchase": data.get("purchase", {})}
        return {"valid": False, "mode": "gumroad", "message": data.get("message", "Invalid license key.")}
