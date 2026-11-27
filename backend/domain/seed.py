from domain.fixtures import ROLLS, WINDOWS, historical_scraps
from domain.history import observations
from domain.scrap_model import train_bundle
from psycopg.types.json import Jsonb

BASELINE_MODEL_CODE = "MODEL-BASELINE"


def seed(conn):
    with conn.cursor() as cursor:
        cursor.executemany(
            """INSERT INTO window_profiles (code, exhibit, finish_code, width_mm, height_mm,
                  bevel_left_mm, bevel_right_mm, bleed_mm, pattern_axis, allow_seam)
               VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT (code) DO NOTHING""",
            WINDOWS,
        )
        cursor.executemany(
            """INSERT INTO film_rolls (code, finish_code, width_mm, edge_damage_mm,
                                     pattern, thickness_um, initial_length_mm)
               VALUES (%s,%s,%s,%s,%s,%s,%s) ON CONFLICT (code) DO NOTHING""",
            ROLLS,
        )
        cursor.executemany(
            """INSERT INTO scrap_observations (observation_code, feed_mm, usable_width_mm,
                    cross_web_mm, bevel_mm, thickness_um, panels, loss_mm)
               VALUES (%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT (observation_code) DO NOTHING""",
            list(historical_scraps()),
        )
    _ensure_baseline_model(conn)


def _ensure_baseline_model(conn):
    conn.execute("SELECT pg_advisory_xact_lock(884302)")
    existing = conn.execute(
        "SELECT 1 FROM scrap_model_versions WHERE code = %s", (BASELINE_MODEL_CODE,),
    ).fetchone()
    if existing:
        return
    bundle = train_bundle(observations(conn))
    conn.execute(
        """INSERT INTO scrap_model_versions (code, state, artifact, hyperparams, feature_bounds,
               training_digest, training_rows, holdout_rows, metrics, created_by, activated_at)
           VALUES (%s,'active',%s,%s,%s,%s,%s,%s,%s,'bootstrap',now())""",
        (BASELINE_MODEL_CODE, bundle["artifact"], Jsonb(bundle["hyperparams"]),
         Jsonb(bundle["feature_bounds"]), bundle["training_digest"], bundle["training_rows"],
         bundle["holdout_rows"], Jsonb(bundle["metrics"])),
    )
