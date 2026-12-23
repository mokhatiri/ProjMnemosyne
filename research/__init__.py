"""The research loop: one question, its evidence, and an answer that shows its dissent.

    corpus.py       every unit of the active workspace, and how close two units are
    judgements.py   ledger of claim-pair judgements, the to-do list and the verdicts
    answer.py       turns cited points into a report; refuses points without evidence
    bank.py         banked insights: superseding, your right/wrong marks, ranking

A model (the assistant connected over MCP, or the Hugging Face reasoner) makes
exactly one kind of decision here: how one claim bears on another. Everything
that follows from those decisions, which claims are corroborated, which are
disputed, what still needs judging, is computed by code from the ledger.
"""
