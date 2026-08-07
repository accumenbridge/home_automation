"""Regenerate the scene JSON in `data/`.

    PYTHONPATH=edge-vision python -m tests.fixtures.generate

**The labels are chosen here, by hand.** Which basket contains how many
unscanned items, how many people walk in and out, which worker is wearing a
helmet -- all of it is written out below by a person deciding what the scene
depicts. This script only expands the repetitive geometry, so that an item's
position at the moment it crosses the scan line is exact arithmetic rather than
a number typed twenty times.

Nothing here reads the pipeline's output. Ground truth produced by running the
system and recording what it said measures only that the system agrees with
itself; `tests/fixtures/scenes.py` explains that separation and
`test_accuracy.py` enforces it by cross-checking every hand-written total
against the scene's own object list.

Regenerating changes the rendered frames, so the digests pinned in
`test_accuracy.STREAM_DIGESTS` will fail until somebody looks at the new
fixtures and decides they are the intended ones. That is the point of pinning
them.
"""
import json
import os
import sys

OUT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data")
_EDGE_VISION = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, _EDGE_VISION)

W, H, FPS = 320, 180, 10.0
WALL = 1786000000.0

# --- till geometry ---------------------------------------------------------
ITEM_SIZE = [24, 20]
ITEM_Y = 100
ITEM_X0, ITEM_X1 = 30, 290
ITEM_TRAVEL = 2.6          # seconds end to end
CROSS_FRACTION = (160 - ITEM_X0) / (ITEM_X1 - ITEM_X0)   # 0.5
CROSS_OFFSET = ITEM_TRAVEL * CROSS_FRACTION              # 1.3 s after enter

TILL_GEOMETRY = {
    "lines": {"scan": [[160, 178], [160, 20]]},
    "zones": {},
    "scan_direction": "forward",
}


def item(name, cross_s, basket, occluded=False, dropout=None):
    enter = round(cross_s - CROSS_OFFSET, 3)
    obj = {
        "id": name,
        "label": "item",
        "enter_s": enter,
        "exit_s": round(enter + ITEM_TRAVEL, 3),
        "from": [ITEM_X0, ITEM_Y],
        "to": [ITEM_X1, ITEM_Y],
        "size": ITEM_SIZE,
        "basket": basket,
        "z": 0,
    }
    if occluded:
        # Occluded for its whole run: the fixture's stand-in for an item the
        # cashier keeps a hand over. Confidence lands around 0.48.
        obj["occluded"] = [[enter, round(enter + ITEM_TRAVEL, 3)]]
        obj["occlusion_fraction"] = 0.7
    if dropout:
        obj["dropout"] = dropout
    return obj


def cashier(until):
    return {
        "id": "cashier", "label": "person",
        "enter_s": 0.0, "exit_s": until,
        "from": [270, 170], "to": [270, 170], "size": [18, 60], "z": 2,
    }


def line(sku, desc, rupees, at_s, voided=False, quantity=1):
    row = {"sku": sku, "description": desc, "quantity": quantity,
           "rupees": rupees, "at_s": round(at_s, 3)}
    if voided:
        row["voided"] = True
    return row


PRICES = [
    ("RICE5", "Rice 5kg", 320.0), ("OIL1", "Coconut oil 1L", 210.0),
    ("SUGAR1", "Sugar 1kg", 48.0), ("TEA250", "Tea 250g", 145.0),
    ("SOAP", "Bath soap", 38.0), ("DAL1", "Toor dal 1kg", 132.0),
    ("MILK", "Milk 500ml", 27.0), ("BREAD", "Bread", 42.0),
]


def priced(i):
    sku, desc, rupees = PRICES[i % len(PRICES)]
    return sku, desc, rupees


# ==========================================================================
# 1. till_lane_clean -- six honest baskets
# ==========================================================================

def till_lane_clean():
    objects = [cashier(50.0)]
    baskets = []
    plan = [
        ("b1", 1.0, 7.0, [2.3, 3.9, 5.5]),
        ("b2", 9.0, 15.0, [10.3, 11.9]),
        ("b3", 17.0, 24.0, [18.3, 19.9, 21.5, 23.1]),
        ("b4", 26.0, 31.0, [27.3]),
        ("b5", 33.0, 40.0, [34.3, 35.9, 37.5]),
        ("b6", 42.0, 48.0, [43.3, 44.9]),
    ]
    n = 0
    for bid, opened, closed, crossings in plan:
        lines = []
        for cross in crossings:
            n += 1
            objects.append(item(f"i{n}", cross, bid))
            sku, desc, rupees = priced(n)
            lines.append(line(sku, desc, rupees, cross + 0.15))
        baskets.append({
            "id": bid, "opened_s": opened, "closed_s": closed,
            "cashier_id": "c-anu", "cashier_name": "Anu Thomas",
            "lines": lines,
            "truth": {"items_on_belt": len(crossings), "unscanned": 0},
        })
    return {
        "scene_id": "till_lane_clean",
        "kind": "till",
        "doc": (
            "Six baskets at one till, every item rung. The precision fixture: "
            "anything this produces is a false accusation. Includes a "
            "two-frame spurious blob in the corner that the tracker's "
            "confirmation threshold has to reject."
        ),
        "camera_id": "till-1", "site_id": "fixture-site", "till_id": "till-1",
        "width": W, "height": H, "fps": FPS, "duration_s": 50.0,
        "seed": 11, "noise_pixels": 40, "wall_start": WALL,
        "till_clock_offset_s": 0.0,
        "geometry": TILL_GEOMETRY,
        "objects": objects,
        "false_blobs": [
            {"label": "item", "at_s": 12.0, "frames": 2, "step_s": 0.1,
             "box": [200, 30, 224, 50]},
            {"label": "item", "at_s": 30.5, "frames": 2, "step_s": 0.1,
             "box": [60, 25, 84, 45]},
        ],
        "gaps_at_s": [],
        "baskets": baskets,
        "ground_truth": {
            "non_scan_baskets": {},
            "item_passes_total": n,
            "note": (
                "Hand-written. Every item on the belt has a POS line within "
                "0.15 s of crossing; no basket contains an unscanned item."
            ),
        },
    }


# ==========================================================================
# 2. till_lane_nonscan -- the recall fixture
# ==========================================================================

def till_lane_nonscan():
    objects = [cashier(52.0)]
    baskets = []
    n = 0

    def add(bid, opened, closed, spec, unscanned, cashier_id="c-ravi",
            cashier_name="Ravi Menon"):
        nonlocal n
        lines = []
        for cross, scanned, kwargs in spec:
            n += 1
            objects.append(item(f"i{n}", cross, bid, **kwargs))
            if scanned in ("yes", "voided"):
                sku, desc, rupees = priced(n)
                lines.append(line(sku, desc, rupees, cross + 0.15,
                                  voided=(scanned == "voided")))
        baskets.append({
            "id": bid, "opened_s": opened, "closed_s": closed,
            "cashier_id": cashier_id, "cashier_name": cashier_name,
            "lines": lines,
            "truth": {"items_on_belt": len(spec), "unscanned": unscanned},
        })

    # b1: clean. Also the basket that measures the till-vs-box clock offset.
    add("b1", 1.0, 8.0, [(2.3, "yes", {}), (3.9, "yes", {}), (5.5, "yes", {})], 0)
    # b2: one item never rung.
    add("b2", 10.0, 17.0,
        [(11.3, "yes", {}), (12.9, "yes", {}), (14.5, "no", {})], 1)
    # b3: two items never rung, in a four-item basket.
    add("b3", 19.0, 26.0,
        [(20.3, "yes", {}), (21.9, "no", {}), (23.5, "yes", {}),
         (25.1, "no", {})], 2)
    # b4: scanned and then voided off the bill while the item went in the bag.
    #     The only case the till can price exactly.
    add("b4", 28.0, 34.0, [(29.3, "yes", {}), (30.9, "voided", {})], 1)
    # b5: clean again.
    add("b5", 36.0, 43.0,
        [(37.3, "yes", {}), (38.9, "yes", {}), (40.5, "yes", {})], 0)
    # b6: an unscanned item the camera could barely see. A deliberate false
    #     negative -- see known_limitations.
    add("b6", 45.0, 50.0,
        [(46.3, "no", {"occluded": True}), (47.9, "yes", {})], 1)

    return {
        "scene_id": "till_lane_nonscan",
        "kind": "till",
        "doc": (
            "Six baskets, four of which contain an item that crossed the belt "
            "and was never rung. b4 is the void-after-scan pattern, which is "
            "the only one the POS can price exactly. b6's unscanned item is "
            "occluded for its whole run and is expected to be missed."
        ),
        "camera_id": "till-1", "site_id": "fixture-site", "till_id": "till-1",
        "width": W, "height": H, "fps": FPS, "duration_s": 52.0,
        "seed": 23, "noise_pixels": 40, "wall_start": WALL,
        "till_clock_offset_s": 0.0,
        "geometry": TILL_GEOMETRY,
        "objects": objects,
        "false_blobs": [
            {"label": "item", "at_s": 8.7, "frames": 2, "step_s": 0.1,
             "box": [230, 28, 254, 48]},
        ],
        "gaps_at_s": [],
        "baskets": baskets,
        "ground_truth": {
            "non_scan_baskets": {"b2": 1, "b3": 2, "b4": 1, "b6": 1},
            "item_passes_total": n,
            "note": (
                "Hand-written from the stimulus: an item is 'unscanned' when "
                "no POS line was authored for it. b4's line exists but is "
                "voided, which is not a scan."
            ),
        },
        "known_limitations": {
            "expected_missed_baskets": ["b6"],
            "why": (
                "b6's unscanned item is occluded for its entire run, so the "
                "fixture detector scores it around 0.48 and the correlator's "
                "min_confidence of 0.55 drops it as evidence. That is the "
                "intended behaviour -- an item the camera could not see "
                "properly must not become an accusation -- and it is the "
                "reason recall here is 0.75 and not 1.0."
            ),
        },
    }


# ==========================================================================
# 3. till_lane_clock_skew -- the till's clock runs four seconds fast
# ==========================================================================

def till_lane_clock_skew():
    objects = [cashier(38.0)]
    baskets = []
    n = 0

    def add(bid, opened, closed, spec, unscanned):
        nonlocal n
        lines = []
        for cross, scanned in spec:
            n += 1
            objects.append(item(f"i{n}", cross, bid))
            if scanned:
                sku, desc, rupees = priced(n)
                lines.append(line(sku, desc, rupees, cross + 0.15))
        baskets.append({
            "id": bid, "opened_s": opened, "closed_s": closed,
            "cashier_id": "c-sini", "cashier_name": "Sini Joseph",
            "lines": lines,
            "truth": {"items_on_belt": len(spec), "unscanned": unscanned},
        })

    add("b1", 1.0, 8.0, [(2.3, True), (3.9, True), (5.5, True)], 0)
    add("b2", 10.0, 17.0, [(11.3, True), (12.9, True)], 0)
    add("b3", 19.0, 26.0, [(20.3, True), (21.9, True), (23.5, False)], 1)
    add("b4", 28.0, 35.0, [(29.3, True), (30.9, True), (32.5, True)], 0)

    return {
        "scene_id": "till_lane_clock_skew",
        "kind": "till",
        "doc": (
            "The same shape as till_lane_nonscan, except the till PC's clock "
            "reads 4.0 s ahead of the vision box's -- further apart than the "
            "3 s correlation window. Exactly one basket contains a real "
            "unscanned item. Without skew correction every basket in this "
            "scene is reported, and three of those reports name an innocent "
            "cashier."
        ),
        "camera_id": "till-1", "site_id": "fixture-site", "till_id": "till-1",
        "width": W, "height": H, "fps": FPS, "duration_s": 38.0,
        "seed": 31, "noise_pixels": 40, "wall_start": WALL,
        "till_clock_offset_s": 4.0,
        "geometry": TILL_GEOMETRY,
        "objects": objects,
        "false_blobs": [],
        "gaps_at_s": [],
        "baskets": baskets,
        "ground_truth": {
            "non_scan_baskets": {"b3": 1},
            "item_passes_total": n,
            "note": (
                "Hand-written. The clock offset is a property of the site, "
                "not of anybody's honesty: b1, b2 and b4 are clean baskets."
            ),
        },
    }


# ==========================================================================
# 4. till_lane_stream_gap -- the camera drops out mid-basket
# ==========================================================================

def till_lane_stream_gap():
    objects = [cashier(30.0)]
    baskets = []
    n = 0

    def add(bid, opened, closed, spec, unscanned):
        nonlocal n
        lines = []
        for cross, scanned, kwargs in spec:
            n += 1
            objects.append(item(f"i{n}", cross, bid, **kwargs))
            if scanned:
                sku, desc, rupees = priced(n)
                lines.append(line(sku, desc, rupees, cross + 0.15))
        baskets.append({
            "id": bid, "opened_s": opened, "closed_s": closed,
            "cashier_id": "c-sini", "cashier_name": "Sini Joseph",
            "lines": lines,
            "truth": {"items_on_belt": len(spec), "unscanned": unscanned},
        })

    add("b1", 1.0, 8.0, [(2.3, True, {}), (3.9, True, {}), (5.5, True, {})], 0)
    # b2's middle item vanishes for 0.4 s across a stream gap. The tracker is
    # reset by the gap, so the same physical item can be re-acquired under a
    # new id and cross the line a second time.
    add("b2", 10.0, 18.0,
        [(11.3, True, {}), (13.5, True, {"dropout": [[12.6, 13.0]]}),
         (15.7, True, {})], 0)

    return {
        "scene_id": "till_lane_stream_gap",
        "kind": "till",
        "doc": (
            "Two baskets, both honest, with a camera stream gap in the middle "
            "of the second. The gap is the mechanism that turns one item into "
            "two track ids; the correlator must decline to judge that basket "
            "rather than report the double count as a non-scan."
        ),
        "camera_id": "till-1", "site_id": "fixture-site", "till_id": "till-1",
        "width": W, "height": H, "fps": FPS, "duration_s": 30.0,
        "seed": 41, "noise_pixels": 40, "wall_start": WALL,
        "till_clock_offset_s": 0.0,
        "geometry": TILL_GEOMETRY,
        "objects": objects,
        "false_blobs": [],
        "gaps_at_s": [12.8],
        "baskets": baskets,
        "ground_truth": {
            "non_scan_baskets": {},
            "item_passes_total": n,
            "note": "Hand-written. Both baskets are honest.",
        },
    }


# ==========================================================================
# 5. store_floor -- footfall and queue length
# ==========================================================================

def store_floor():
    objects = []
    # Two and a half seconds of walk, four seconds apart. The gap is not
    # cosmetic: at a 1 s tracker max_age, a walker who leaves where the next
    # one arrives is *associated with them*, and the two become one track. The
    # attendance tests read track identity, so a fixture that merged people
    # would silently measure something else.
    walkers = [
        ("w1", 1.0, "in"), ("w2", 5.0, "in"), ("o1", 9.0, "out"),
        ("w3", 13.0, "in"), ("w4", 17.0, "in"), ("o2", 21.0, "out"),
        ("w5", 25.0, "in"),
    ]
    for name, start, direction in walkers:
        a, b = (40, 190) if direction == "in" else (190, 40)
        objects.append({
            "id": name, "label": "person",
            "enter_s": start, "exit_s": start + 2.5,
            "from": [a, 140], "to": [b, 140], "size": [18, 60], "z": 0,
        })
    for name, x, enter, exit_s in (
        ("q1", 220, 2.0, 30.0), ("q2", 252, 5.0, 30.0), ("q3", 284, 8.0, 26.0)
    ):
        objects.append({
            "id": name, "label": "person",
            "enter_s": enter, "exit_s": exit_s,
            "from": [x, 170], "to": [x, 170], "size": [18, 60], "z": 1,
        })
    return {
        "scene_id": "store_floor",
        "kind": "floor",
        "doc": (
            "A shop door and a till queue. Five people in, two out, and a "
            "queue that builds to three and then clears."
        ),
        "camera_id": "floor-1", "site_id": "fixture-site",
        "width": W, "height": H, "fps": FPS, "duration_s": 38.0,
        "seed": 53, "noise_pixels": 40, "wall_start": WALL,
        "geometry": {
            "lines": {"door": [[80, 179], [80, 20]]},
            "zones": {"queue": [[205, 115], [315, 115], [315, 179], [205, 179]]},
        },
        "objects": objects,
        "false_blobs": [],
        "gaps_at_s": [],
        "ground_truth": {
            "footfall_in": 5,
            "footfall_out": 2,
            "final_occupancy": 3,
            "queue_max_length": 3,
            "queue_long_events": 1,
            "queue_cleared_events": 1,
            "expected_queue_long_between_s": [12.5, 14.5],
            "expected_queue_cleared_between_s": [34.0, 36.5],
            "note": (
                "Hand-written from the stimulus: w1..w5 walk left to right "
                "through the door line, o1 and o2 walk right to left. q1..q3 "
                "stand inside the queue polygon."
            ),
        },
    }


# ==========================================================================
# 6. after_hours -- intrusion out of hours, and PPE in the bay
# ==========================================================================

def after_hours(wall_start):
    objects = []
    # pA: no helmet, walks through the PPE bay. The violation.
    objects.append({
        "id": "pA", "label": "person", "enter_s": 2.0, "exit_s": 12.0,
        "from": [40, 150], "to": [290, 150], "size": [18, 60], "z": 0,
    })
    # pB: same walk, wearing a helmet. Must produce nothing.
    objects.append({
        "id": "pB", "label": "person", "enter_s": 14.0, "exit_s": 24.0,
        "from": [40, 150], "to": [290, 150], "size": [18, 60], "z": 0,
    })
    objects.append({
        "id": "pB-helmet", "label": "helmet", "enter_s": 14.0, "exit_s": 24.0,
        "from": [40, 100], "to": [290, 100], "size": [14, 10], "z": 1,
    })
    # pC: no helmet, but standing against the bottom edge of frame where the
    # camera cannot see all of them. The rule must abstain.
    objects.append({
        "id": "pC", "label": "person", "enter_s": 26.0, "exit_s": 33.0,
        "from": [180, 179], "to": [290, 179], "size": [18, 60], "z": 0,
    })
    return {
        "scene_id": "after_hours",
        "kind": "premises",
        "doc": (
            "02:30 local, shop shut. Three people cross the floor: one "
            "without a helmet in the PPE bay, one with, and one standing "
            "against the bottom edge of frame where the camera cannot see "
            "whether they are wearing anything."
        ),
        "camera_id": "bay-1", "site_id": "fixture-site",
        "width": W, "height": H, "fps": FPS, "duration_s": 35.0,
        "seed": 67, "noise_pixels": 40, "wall_start": wall_start,
        "geometry": {
            "lines": {},
            "zones": {
                "floor": [[20, 60], [300, 60], [300, 179], [20, 179]],
                "ppe_bay": [[160, 115], [315, 115], [315, 180], [160, 180]],
            },
        },
        "objects": objects,
        "false_blobs": [],
        "gaps_at_s": [],
        "ground_truth": {
            "after_hours_people": 3,
            "after_hours_events_with_cooldown": 1,
            "ppe_violations": 1,
            "ppe_violation_objects": ["pA"],
            "ppe_abstentions_expected": True,
            "expected_ppe_violation_between_s": [8.0, 10.0],
            "note": (
                "Hand-written. The single after-hours event is the rule's "
                "300 s cooldown doing its job: three intrusions inside five "
                "minutes is one thing to tell somebody, not three."
            ),
        },
    }


# ==========================================================================
# 7. shelf_aisle -- a gap that a shopper stands in front of
# ==========================================================================

def shelf_aisle():
    return {
        "scene_id": "shelf_aisle",
        "kind": "aisle",
        "doc": (
            "A hole appears in a shelf face at t=5 and is restocked at t=30. "
            "A shopper stands in front of it from t=8 to t=13, during which "
            "the camera cannot see the shelf at all. The persist timer must "
            "pause rather than reset, or a busy aisle never reports a gap."
        ),
        "camera_id": "aisle-3", "site_id": "fixture-site",
        "width": W, "height": H, "fps": FPS, "duration_s": 34.0,
        "seed": 71, "noise_pixels": 40, "wall_start": WALL,
        "geometry": {
            "lines": {},
            "zones": {"shelf": [[100, 40], [220, 40], [220, 112], [100, 112]]},
        },
        "objects": [
            {"id": "gap", "label": "shelf_gap", "enter_s": 5.0, "exit_s": 30.0,
             "from": [160, 90], "to": [160, 90], "size": [30, 24], "z": 0},
            {"id": "shopper", "label": "person", "enter_s": 8.0, "exit_s": 13.0,
             "from": [160, 120], "to": [160, 120], "size": [40, 60], "z": 3},
        ],
        "false_blobs": [],
        "gaps_at_s": [],
        "ground_truth": {
            "shelf_gap_events": 1,
            "shelf_restocked_events": 1,
            "gap_first_seen_s": 5.0,
            "occluded_from_s": 8.0,
            "occluded_to_s": 13.0,
            "persist_s": 10.0,
            "vanish_grace_s": 2.0,
            "expected_gap_event_between_s": [19.5, 22.0],
            "expected_restock_between_s": [31.0, 33.5],
            "note": (
                "Hand-written. With a 10 s persist and five seconds of "
                "occlusion that pauses rather than resets it, the gap becomes "
                "reportable at about t=20."
            ),
        },
    }


def main():
    from pipeline.rules.retail import local_minutes
    # Find a wall clock that is 02:30 on a Wednesday, IST.
    wall = WALL
    for _ in range(20000):
        day, minute, _date = local_minutes(wall, 330)
        if day == "wed" and minute == 150:
            break
        wall += 60.0
    else:  # pragma: no cover
        raise SystemExit("could not find an after-hours wall clock")

    scenes = [
        till_lane_clean(), till_lane_nonscan(), till_lane_clock_skew(),
        till_lane_stream_gap(), store_floor(), after_hours(wall),
        shelf_aisle(),
    ]
    os.makedirs(OUT, exist_ok=True)
    for scene in scenes:
        path = os.path.join(OUT, f"{scene['scene_id']}.json")
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(scene, fh, indent=2, sort_keys=False)
            fh.write("\n")
        print("wrote", path)


if __name__ == "__main__":
    main()
