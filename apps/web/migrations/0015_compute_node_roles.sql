-- Existing credentials remain registered; an operator assigns their role by checking the original token fingerprint.
ALTER TABLE compute_nodes ADD COLUMN role TEXT CHECK (role IN ('research', 'dataset'));
