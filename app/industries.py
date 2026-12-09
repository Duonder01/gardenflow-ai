from __future__ import annotations

INDUSTRY_PROFILES: dict[str, dict] = {
    "landscaping": {
        "label": "Landscaping & Lawn Care",
        "job_types": [
            {"value": "mowing", "label": "Mowing"},
            {"value": "hedging", "label": "Hedging"},
            {"value": "tree_work", "label": "Tree Work"},
            {"value": "planting", "label": "Planting"},
            {"value": "pruning", "label": "Pruning"},
            {"value": "weeding", "label": "Weeding"},
            {"value": "cleanup", "label": "Cleanup"},
        ],
        "templates": [
            {"label": "Lawn Mowing", "type": "mowing", "dur": 60, "workers": 3, "vehicle": "truck", "equip": "mower_trailer"},
            {"label": "Hedge Trim", "type": "hedging", "dur": 75, "workers": 3, "vehicle": "any", "equip": ""},
            {"label": "Tree Work", "type": "tree_work", "dur": 120, "workers": 4, "vehicle": "truck", "equip": "chipper"},
            {"label": "Garden Beds", "type": "planting", "dur": 90, "workers": 3, "vehicle": "van", "equip": ""},
        ],
        "gear_map": {
            "mowing": ["Commercial Mowers", "String Trimmers", "Leaf Blower"],
            "hedging": ["Hedge Trimmers", "Cleanup Tarps", "Step Ladder"],
            "tree_work": ["Chainsaws", "Pole Saw", "Safety Gear"],
            "planting": ["Shovels & Trowels", "Watering Cans", "Mulch/Soil"],
            "pruning": ["Hand Pruners", "Loppers", "Debris Bags"],
            "weeding": ["Weeding Tools", "Green-Waste Bags", "Knee Pads"],
            "cleanup": ["Rakes", "Tarps", "Debris Bins"],
        },
        "default_vehicles": [
            {"name": "Truck 1", "type": "truck", "cap": 5},
            {"name": "Van 1", "type": "van", "cap": 5},
        ],
        "equipment_options": [
            {"value": "mower_trailer", "label": "Mower Trailer"},
            {"value": "chipper", "label": "Chipper"},
            {"value": "pruners", "label": "Pruners"},
        ],
        "default_skills": "mowing,hedging",
        "ai_examples": [
            {"label": "Worker sick", "prompt": "Carlos called in sick today"},
            {"label": "Team delayed", "prompt": "Team 1 is running 45 minutes behind"},
            {"label": "Vehicle down", "prompt": "Truck 1 broke down"},
        ],
    },
    "cleaning": {
        "label": "Cleaning & Janitorial",
        "job_types": [
            {"value": "standard_clean", "label": "Standard Clean"},
            {"value": "deep_clean", "label": "Deep Clean"},
            {"value": "move_out", "label": "Move-In / Move-Out"},
            {"value": "commercial_clean", "label": "Commercial / Office"},
            {"value": "window_clean", "label": "Window Cleaning"},
        ],
        "templates": [
            {"label": "Standard Clean", "type": "standard_clean", "dur": 90, "workers": 2, "vehicle": "any", "equip": ""},
            {"label": "Deep Clean", "type": "deep_clean", "dur": 180, "workers": 3, "vehicle": "van", "equip": ""},
            {"label": "Move-Out Clean", "type": "move_out", "dur": 210, "workers": 3, "vehicle": "van", "equip": ""},
            {"label": "Office Clean", "type": "commercial_clean", "dur": 120, "workers": 2, "vehicle": "any", "equip": ""},
        ],
        "gear_map": {
            "standard_clean": ["HEPA Vacuum", "Microfiber Kit", "All-Purpose Cleaners"],
            "deep_clean": ["Steam Cleaner", "HEPA Vacuum", "Scrub Brushes & Degreaser"],
            "move_out": ["Oven/Fridge Kit", "Carpet Extractor", "Trash Bags"],
            "commercial_clean": ["Commercial Mop & Bucket", "Disinfectant", "Restroom Restock"],
            "window_clean": ["Squeegee Kit", "Extension Pole", "Glass Solution"],
        },
        "default_vehicles": [
            {"name": "Service Van 1", "type": "van", "cap": 4},
            {"name": "Service Van 2", "type": "van", "cap": 4},
        ],
        "equipment_options": [
            {"value": "steam_cleaner", "label": "Steam Cleaner"},
            {"value": "carpet_extractor", "label": "Carpet Extractor"},
            {"value": "extension_pole", "label": "Extension Pole"},
        ],
        "default_skills": "standard_clean,deep_clean",
        "ai_examples": [
            {"label": "Cleaner sick", "prompt": "Sarah called in sick today"},
            {"label": "Running behind", "prompt": "Team 1 is running 30 minutes behind"},
            {"label": "Van issue", "prompt": "Service Van 1 broke down"},
        ],
    },
    "pool": {
        "label": "Pool & Spa Service",
        "job_types": [
            {"value": "weekly_service", "label": "Weekly Pool Service"},
            {"value": "filter_repair", "label": "Filter / Pump Repair"},
            {"value": "pool_opening", "label": "Opening / Closing"},
            {"value": "green_pool", "label": "Algae / Shock Recovery"},
        ],
        "templates": [
            {"label": "Weekly Service", "type": "weekly_service", "dur": 45, "workers": 1, "vehicle": "truck", "equip": ""},
            {"label": "Equipment Repair", "type": "filter_repair", "dur": 90, "workers": 2, "vehicle": "van", "equip": ""},
            {"label": "Pool Opening", "type": "pool_opening", "dur": 150, "workers": 2, "vehicle": "truck", "equip": ""},
        ],
        "gear_map": {
            "weekly_service": ["Test Kit", "Chlorine & Acid", "Skimmer & Brush", "Pool Vacuum"],
            "filter_repair": ["PVC & Sealant Kit", "Multimeter", "Replacement Cartridges"],
            "pool_opening": ["Cover Pump", "Winter Plugs", "Startup Chemicals"],
            "green_pool": ["Shock Treatment", "Flocculant", "Heavy-Duty Vacuum"],
        },
        "default_vehicles": [
            {"name": "Pool Truck 1", "type": "truck", "cap": 2},
            {"name": "Service Van 1", "type": "van", "cap": 3},
        ],
        "equipment_options": [
            {"value": "pool_vacuum", "label": "Pool Vacuum"},
            {"value": "chemical_kit", "label": "Chemical & Test Kit"},
            {"value": "cover_pump", "label": "Cover Pump"},
        ],
        "default_skills": "weekly_service,filter_repair",
        "ai_examples": [
            {"label": "Tech sick", "prompt": "Mike called in sick today"},
            {"label": "Route delay", "prompt": "Team 1 is running 40 minutes behind"},
            {"label": "Truck issue", "prompt": "Pool Truck 1 broke down"},
        ],
    },
    "trades": {
        "label": "HVAC / Plumbing / Electrical",
        "job_types": [
            {"value": "maintenance", "label": "Routine Maintenance"},
            {"value": "diagnostic", "label": "Diagnostic / Repair"},
            {"value": "installation", "label": "Full Installation"},
            {"value": "emergency", "label": "Emergency Call"},
        ],
        "templates": [
            {"label": "Diagnostic", "type": "diagnostic", "dur": 75, "workers": 1, "vehicle": "van", "equip": ""},
            {"label": "Maintenance", "type": "maintenance", "dur": 60, "workers": 1, "vehicle": "van", "equip": ""},
            {"label": "Installation", "type": "installation", "dur": 240, "workers": 3, "vehicle": "truck", "equip": ""},
        ],
        "gear_map": {
            "maintenance": ["Diagnostic Gauges", "Filter Stock", "Multimeter"],
            "diagnostic": ["Diagnostic Kit", "Spare Parts Bin", "Drop Cloths"],
            "installation": ["New Unit / Hardware", "Brazing / Pipe Kit", "Heavy Dolly"],
            "emergency": ["Emergency Repair Kit", "Shutoff Tools", "Safety Gear"],
        },
        "default_vehicles": [
            {"name": "Service Van 1", "type": "van", "cap": 3},
            {"name": "Box Truck 1", "type": "truck", "cap": 4},
        ],
        "equipment_options": [
            {"value": "diagnostic_kit", "label": "Diagnostic Kit"},
            {"value": "brazing_kit", "label": "Brazing / Pipe Kit"},
            {"value": "heavy_dolly", "label": "Heavy Dolly"},
        ],
        "default_skills": "maintenance,diagnostic",
        "ai_examples": [
            {"label": "Tech out", "prompt": "Alex called in sick today"},
            {"label": "Job ran long", "prompt": "Team 1 is running 60 minutes behind"},
            {"label": "Van down", "prompt": "Service Van 1 broke down"},
        ],
    },
    "moving": {
        "label": "Moving & Junk Removal",
        "job_types": [
            {"value": "local_move", "label": "Local Move"},
            {"value": "junk_haul", "label": "Junk Removal"},
            {"value": "packing", "label": "Packing Service"},
            {"value": "delivery", "label": "Furniture Delivery"},
        ],
        "templates": [
            {"label": "Local Move", "type": "local_move", "dur": 240, "workers": 4, "vehicle": "truck", "equip": ""},
            {"label": "Junk Haul", "type": "junk_haul", "dur": 90, "workers": 2, "vehicle": "dump_truck", "equip": ""},
            {"label": "Delivery", "type": "delivery", "dur": 60, "workers": 2, "vehicle": "truck", "equip": ""},
        ],
        "gear_map": {
            "local_move": ["Moving Blankets", "Ratchet Straps", "Hand Trucks & Dollies"],
            "junk_haul": ["Heavy Gloves", "Brooms & Shovels", "Tie-Down Straps"],
            "packing": ["Boxes & Tape", "Bubble Wrap", "Markers"],
            "delivery": ["Padded Dollies", "Furniture Straps", "Floor Runners"],
        },
        "default_vehicles": [
            {"name": "Box Truck 1", "type": "truck", "cap": 4},
            {"name": "Dump Truck 1", "type": "dump_truck", "cap": 3},
        ],
        "equipment_options": [
            {"value": "moving_dollies", "label": "Moving Dollies"},
            {"value": "liftgate", "label": "Liftgate"},
            {"value": "packing_kit", "label": "Packing Kit"},
        ],
        "default_skills": "local_move,junk_haul",
        "ai_examples": [
            {"label": "Mover sick", "prompt": "Dave called in sick today"},
            {"label": "Traffic delay", "prompt": "Team 1 is running 45 minutes behind"},
            {"label": "Truck issue", "prompt": "Box Truck 1 broke down"},
        ],
    },
    "custom": {
        "label": "Other Field Service",
        "job_types": [
            {"value": "service_call", "label": "Service Call"},
            {"value": "installation", "label": "Installation"},
            {"value": "inspection", "label": "Inspection"},
            {"value": "maintenance", "label": "Maintenance"},
        ],
        "templates": [
            {"label": "Service Call", "type": "service_call", "dur": 60, "workers": 2, "vehicle": "any", "equip": ""},
            {"label": "Installation", "type": "installation", "dur": 120, "workers": 3, "vehicle": "truck", "equip": ""},
        ],
        "gear_map": {
            "service_call": ["Standard Service Kit"],
            "installation": ["Install Tools & Hardware"],
            "inspection": ["Inspection Checklist & Tablet"],
            "maintenance": ["Maintenance Kit"],
        },
        "default_vehicles": [
            {"name": "Vehicle 1", "type": "truck", "cap": 4},
            {"name": "Vehicle 2", "type": "van", "cap": 4},
        ],
        "equipment_options": [
            {"value": "standard_kit", "label": "Standard Kit"},
            {"value": "install_tools", "label": "Install Tools"},
        ],
        "default_skills": "service_call,maintenance",
        "ai_examples": [
            {"label": "Worker sick", "prompt": "Alex called in sick today"},
            {"label": "Team delayed", "prompt": "Team 1 is running 30 minutes behind"},
            {"label": "Vehicle down", "prompt": "Vehicle 1 broke down"},
        ],
    },
}


def get_industry_profile(industry: str | None) -> dict:
    key = (industry or "landscaping").strip().lower()
    return INDUSTRY_PROFILES.get(key, INDUSTRY_PROFILES["landscaping"])
