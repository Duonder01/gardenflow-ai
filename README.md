# GardenFlow AI Dispatch

A workable, real-time AI crew & vehicle scheduler built for gardening/landscaping companies (15–20 workers in teams, trucks & vans).

## What It Handles
- **Sudden Sick Calls:** Marks a worker sick, checks if their team still has enough hands and a valid driver, pulls in an available floater, or redistributes jobs to other qualified teams.
- **Running Behind / Delays:** Cascades a team's remaining jobs forward and automatically offloads jobs pushed past 5:00 PM to teams with open capacity.
- **Truck vs. Van Breakdowns:** Swaps in a spare vehicle if available, or moves truck-only jobs (e.g., mower trailer / chipper) away from van-only crews.
- **AI Natural-Language Bar:** Type plain English like *"Carlos called in sick"* or *"Truck 3 broke down"* — uses Gemini or OpenAI if configured, or a built-in smart parser with zero API key required.

## Run Locally
```bash
pip install -r requirements.txt
uvicorn app.main:app --reload --port 8000
```
Open http://localhost:8000 in your browser.

## Deploy to Render
1. Push this folder to GitHub.
2. In Render, click **New + -> Blueprint** (or **Web Service**) and connect the repo (uses `render.yaml`).
3. Optional environment variables:
   - `GEMINI_API_KEY` or `OPENAI_API_KEY` (for LLM-powered natural language parsing)
   - `APP_PASSWORD` (simple company login)
   - `GUMROAD_PRODUCT_ID` (if you want to gate/sell access via Gumroad license keys)
   - `DATABASE_URL` (Render PostgreSQL connection string for persistent production data)
