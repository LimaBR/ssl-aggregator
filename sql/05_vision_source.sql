-- =============================================================================
-- Migration: vision rows carry the camera's own capture time, the logger run
-- and the source (dji-relay spec 9.3). Apply once to an existing robot_data:
--     sudo -u postgres psql -v ON_ERROR_STOP=1 -d robot_data < sql/05_vision_source.sql
-- (stdin, so the postgres user need not read files in the home directory)
-- Safe to re-run. Nullable columns only: existing rows and queries keep working.
-- =============================================================================
\connect robot_data
BEGIN;

-- t_capture_camera: SSL_DetectionFrame.t_capture_camera as sent by SSL-Vision,
--   raw, in the unit of the capture module (ns for V4L, s for Video).
--   NULL when SSL-Vision does not send it.
-- capture_session: vision_logger start time, one value per run (as robot.telemetry).
-- source: 'live', or 'replay:<file>' for a replayed recording (VISION_SOURCE).
--   NULL on rows written before this change = live.
ALTER TABLE vision.robot_detection
    ADD COLUMN IF NOT EXISTS t_capture_camera DOUBLE PRECISION,
    ADD COLUMN IF NOT EXISTS capture_session  TIMESTAMPTZ,
    ADD COLUMN IF NOT EXISTS source           TEXT;

ALTER TABLE vision.ball_detection
    ADD COLUMN IF NOT EXISTS t_capture_camera DOUBLE PRECISION,
    ADD COLUMN IF NOT EXISTS capture_session  TIMESTAMPTZ,
    ADD COLUMN IF NOT EXISTS source           TEXT;

-- Per-run, per-camera ordering (the analysis selects the drone camera of one run).
CREATE INDEX IF NOT EXISTS robot_detection_session_idx
    ON vision.robot_detection (capture_session, camera_id, t_capture);
CREATE INDEX IF NOT EXISTS ball_detection_session_idx
    ON vision.ball_detection (capture_session, camera_id, t_capture);

COMMIT;
