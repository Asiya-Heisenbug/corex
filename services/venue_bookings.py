from database import classrooms, client, hall_bookings


def create_venue_booking(venue_id, start_at, end_at, booking, extra_documents=()):
    conflict_query = {
        "venue_id": venue_id,
        "status": {"$ne": "cancelled"},
        "start_at": {"$lt": end_at},
        "end_at": {"$gt": start_at},
    }

    def create_in_transaction(session):
        if hall_bookings.find_one(conflict_query, {"_id": 1}, session=session):
            return False

        room_result = classrooms.update_one(
            {
                "_id": venue_id,
                "is_bookable": True,
                "availability_status": "available",
            },
            {"$inc": {"booking_lock_version": 1}},
            session=session,
        )
        if room_result.matched_count != 1:
            return False

        for collection, document in extra_documents:
            collection.insert_one(document, session=session)
        hall_bookings.insert_one(booking, session=session)
        return True

    with client.start_session() as session:
        return session.with_transaction(create_in_transaction)
