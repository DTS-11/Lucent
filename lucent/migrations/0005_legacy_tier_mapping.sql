-- Keep the canonical subscription table's numeric entitlement stable.
-- Legacy tier 1 is the current Plus tier; Free and Pro remain 0 and 2.
UPDATE subscriptions
SET tier = CASE tier WHEN 1 THEN 1 WHEN 2 THEN 2 ELSE 0 END
WHERE tier IS DISTINCT FROM CASE tier WHEN 1 THEN 1 WHEN 2 THEN 2 ELSE 0 END;
