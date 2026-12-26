"""Make staging's public challenges live, so that every part of them can be tested."""


def reopen_challenges(cursor):
    """Move past end dates a year ahead. Hidden challenges stay hidden.

    This changes the rows directly. Saving a challenge through Django would also
    ask AWS to change its scoring workers.
    """
    cursor.execute(
        "UPDATE challenge SET end_date = now() + interval '1 year'"
        " WHERE published AND approved_by_admin AND NOT is_disabled"
        " AND end_date < now()"
    )
    challenges = cursor.rowcount
    cursor.execute(
        "UPDATE challenge_phase SET end_date = challenge.end_date"
        " FROM challenge WHERE challenge.id = challenge_phase.challenge_id"
        " AND challenge.published AND challenge.approved_by_admin"
        " AND NOT challenge.is_disabled AND challenge.end_date > now()"
        " AND challenge_phase.end_date < now()"
    )
    print(f"Reopened {challenges} challenges and {cursor.rowcount} phases.")
