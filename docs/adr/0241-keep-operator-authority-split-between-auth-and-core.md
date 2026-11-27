# Keep researcher administration in Auth

Auth owns singleton Operator assignment, Researcher and Login Session views, session-bound confirmation and session revocation. Revoking sessions requires a fresh email-verification code scoped to the exact action. Access to the Contabo host and its writable market-data volume authorizes data publication. Research product sessions only read that data.
