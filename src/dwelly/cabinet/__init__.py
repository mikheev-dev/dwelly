"""The operator cabinet: a separate Streamlit service that talks only to Postgres.

Parts: `view` (pure helpers: ordering, sim-time texts, labels, cost), `queries` (`CabinetQueries`:
read queries and the operator's decision writes), `app` (the Streamlit script,
`streamlit run src/dwelly/cabinet/app.py`). The cabinet never sends mail: it writes
`operator_decision` events and status changes, and the agent acts on them.
"""
