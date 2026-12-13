from collections import OrderedDict

from switch_core.bridges.collaboration.whatsapp.memory import PhoneBook, remember


class TestRemember:
    def test_the_entry_set_longest_ago_is_forgotten_first(self) -> None:
        store: OrderedDict[str, int] = OrderedDict()
        for key, value in [("a", 1), ("b", 2), ("a", 3), ("c", 4)]:
            remember(store, key, value, 2)

        assert list(store.items()) == [("a", 3), ("c", 4)]


class TestPhoneBook:
    def test_a_number_is_found_both_ways(self) -> None:
        book = PhoneBook(10)
        book.note("US.1", "15550001")

        assert book.number_of("US.1") == "15550001"
        assert book.user_id_of("15550001") == "US.1"

    def test_a_number_given_for_another_account_is_no_longer_the_first_ones(
        self,
    ) -> None:
        book = PhoneBook(10)
        book.note("US.1", "15550001")
        book.note("US.2", "15550001")

        assert book.number_of("US.1") is None
        assert book.number_of("US.2") == "15550001"
        assert book.user_id_of("15550001") == "US.2"

    def test_a_persons_new_number_frees_the_old_one(self) -> None:
        book = PhoneBook(10)
        book.note("US.1", "15550001")
        book.note("US.1", "15550002")

        assert book.number_of("US.1") == "15550002"
        assert book.user_id_of("15550001") is None
        assert book.user_id_of("15550002") == "US.1"

    def test_the_person_noted_longest_ago_is_forgotten_both_ways(self) -> None:
        book = PhoneBook(2)
        book.note("US.1", "15550001")
        book.note("US.2", "15550002")
        book.note("US.1", "15550001")
        book.note("US.3", "15550003")

        assert book.number_of("US.2") is None
        assert book.user_id_of("15550002") is None
        assert book.number_of("US.1") == "15550001"
        assert book.number_of("US.3") == "15550003"
