-- Ok looks in a row since the last problem look, while a problem message is open: "back to normal"
-- is sent only after several (see docs/DESIGN.md section 15.6).
ALTER TABLE notify_state ADD COLUMN ok_looks integer NOT NULL DEFAULT 0 CHECK (ok_looks >= 0);
