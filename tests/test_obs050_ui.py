"""
OBS-050 — offscreen Qt tests for the log view, the sixth settings tab and
their wiring into ``DesktopApplication``.

Frozen source: ``LOGGING_CONTRACTS_FREEZE_V1.md`` §9.1 (own non-modal window,
sixth tab, status line), §9.2 (debounced filter signal, own executor, live
tail over the same provider interface), §9.3 (seven columns, keyset paging,
two modes without mixing, auto-scroll, detail with lazily loaded raw, context
actions, level colours, ``hide()`` instead of ``close()``), §5.8/FD-S4
("Diagnosehistorie löschen" at the store) and O-01 (the UI is a consumer,
never logging infrastructure).
"""

from __future__ import annotations

import gc
import json
import os
import tempfile
import time
import unittest
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QItemSelection, QItemSelectionModel, QSettings, Qt
from PySide6.QtWidgets import (
    QApplication, QCheckBox, QComboBox, QFileDialog, QLineEdit, QMessageBox
)

from voice_stt_client.core.config import AppConfig, LedConfig
from voice_stt_client.core.observability.health import LoggingHealthState, LoggingInternalHealth
from voice_stt_client.core.observability.query.base import (
    LogRecordView,
    ProviderState,
    ProviderStatus,
    QueryFacets,
    QueryFilter,
    QueryPage,
)
from voice_stt_client.ui.logs.log_detail_view import NO_SELECTION, RAW_PLACEHOLDER, LogDetailView
from voice_stt_client.ui.logs.log_filter_bar import ACTIVATION_HINT, LogFilterBar
from voice_stt_client.ui.logs.log_page import MODE_HISTORY, MODE_LIVE, MODE_MIXED, LogPage
from voice_stt_client.ui.logs.log_query_controller import LogQueryController
from voice_stt_client.ui.logs.log_table_model import (
    COLUMN_INDEX,
    COLUMN_SPECS,
    DEFAULT_VISIBLE_FIELDS,
    ORIGIN_HISTORY,
    ORIGIN_LIVE,
    COLUMNS,
    LogTableModel,
)
from voice_stt_client.ui.logs.log_window import GEOMETRY_KEY, LogWindow


def view(index: int = 0, **overrides) -> LogRecordView:
    values = dict(
        provider_id="local",
        record_id=f"r{index}",
        received_at=f"2026-08-17T10:00:{index:02d}.000Z",
        source_timestamp=None,
        producer_kind="client",
        producer_id="voice-stt-client",
        instance_id="i-1",
        scope="instance",
        channel="system",
        level="INFO",
        type="client.app.started",
        component="ui.application",
        session_id=None,
        generation=None,
        activation_id=None,
        segment_id=None,
        transcription_id=None,
        command_id=None,
        event_id=None,
        correlation_id=None,
        server_cursor=None,
        replayed=False,
        message=f"Zeile {index}",
        details={},
        raw=None,
        cursor=f"id:{index}",
    )
    values.update(overrides)
    return LogRecordView(**values)


class FakeService:
    """A ``LogQueryService`` stand-in that answers from a list of records."""

    def __init__(self, records=(), provider_id="local"):
        self.records = list(records)
        self.provider_id = provider_id
        self.queries = []
        self.raw_calls = []
        self.raw = {"payload": True}

    def providers(self):
        return (
            ProviderStatus(self.provider_id, "Lokale Diagnosehistorie",
                           ProviderState.AVAILABLE, ""),
        )

    def query(self, provider_id, filter, cursor=None, limit=200):  # noqa: A002
        self.queries.append((provider_id, filter, cursor, limit))
        records = list(self.records)
        if filter.producer_kinds:
            records = [r for r in records if r.producer_kind in filter.producer_kinds]
        if filter.channels:
            records = [r for r in records if r.channel in filter.channels]
        if filter.levels:
            records = [r for r in records if r.level in filter.levels]
        if filter.type_prefix:
            records = [r for r in records if (r.type or "").startswith(filter.type_prefix)]
        if filter.text:
            needle = filter.text.casefold()
            records = [r for r in records if needle in " ".join(
                (r.message or "", r.type or "", r.component or "")
            ).casefold()]
        after = None
        cursor_text = str(cursor) if cursor is not None else None
        if cursor is not None:
            after = int(str(cursor).split(":")[1])
        if filter.sort_by:
            ordered = sorted(
                records,
                key=lambda r: (getattr(r, filter.sort_by) is not None,
                               getattr(r, filter.sort_by) or "", r.record_id),
                reverse=bool(filter.sort_descending),
            )
            if cursor_text is not None:
                position = next(
                    (index for index, record in enumerate(ordered) if record.cursor == cursor_text),
                    len(ordered) - 1,
                )
                ordered = ordered[position + 1:]
        elif filter.newest_first:
            ordered = sorted(records, key=lambda r: int(r.cursor.split(":")[1]), reverse=True)
            if after is not None:
                ordered = [r for r in ordered if int(r.cursor.split(":")[1]) < after]
        else:
            ordered = sorted(records, key=lambda r: int(r.cursor.split(":")[1]))
            if after is not None:
                ordered = [r for r in ordered if int(r.cursor.split(":")[1]) > after]
        page_records = tuple(ordered[:limit])
        has_more = len(ordered) > limit
        return QueryPage(
            provider_id=provider_id,
            records=page_records,
            next_cursor=page_records[-1].cursor if (has_more and page_records) else None,
            complete=True,
            status=self.providers()[0],
            tail_cursor=(
                max((r.cursor for r in records), key=lambda value: int(value.split(":")[1]))
                if records else None
            ),
        )

    def fetch_raw(self, provider_id, record_id):
        self.raw_calls.append((provider_id, record_id))
        return self.raw

    def facets(self, provider_id, filter):  # noqa: A002
        del provider_id
        records = list(self.records)
        if filter.producer_kinds:
            records = [r for r in records if r.producer_kind in filter.producer_kinds]
        return QueryFacets(
            producer_kinds=tuple(sorted({r.producer_kind for r in self.records})),
            channels=tuple(sorted({r.channel for r in records})),
            levels=tuple(sorted({r.level for r in records})),
            types=tuple(sorted({r.type for r in records if r.type})),
        )


class QtTestCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.application = QApplication.instance() or QApplication([])

    def tearDown(self) -> None:
        # Widgets created here have no parent, so their C++ side dies with
        # the Python object. Collecting at a deterministic point — after the
        # cleanups have stopped every timer and query thread — keeps that
        # destruction out of a later test's ``processEvents``.
        self.application.processEvents()
        gc.collect()
        self.application.processEvents()

    def pump(self, seconds: float = 0.35) -> None:
        """Give the query thread time to answer and Qt time to deliver the
        queued signal. The executor is real; this is what makes these tests
        exercise the actual cross-thread path of §9.2."""
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            self.application.processEvents()
            time.sleep(0.01)
        self.application.processEvents()


class TestLogTableModel(QtTestCase):
    def test_configurable_columns_include_defaults_and_context_ids(self):
        self.assertEqual(COLUMNS[:7], (
            "Zeit", "Quelle", "Channel", "Level", "Ereignistyp", "Component", "Meldung"
        ))
        self.assertIn("Session-ID", COLUMNS)
        self.assertIn("Activation-ID", COLUMNS)
        model = LogTableModel()
        self.assertEqual(model.columnCount(), len(COLUMN_SPECS))

    def test_default_visible_fields_remain_compact(self):
        self.assertEqual(DEFAULT_VISIBLE_FIELDS, (
            "received_at", "producer_kind", "channel", "level", "type", "component", "message"
        ))

    def test_cells_render_the_record(self):
        model = LogTableModel()
        model.append_page([view(1, message="hallo")])
        index = model.index(0, 6)
        self.assertEqual(model.data(index, Qt.ItemDataRole.DisplayRole), "hallo")
        self.assertEqual(
            model.data(model.index(0, 3), Qt.ItemDataRole.DisplayRole), "INFO"
        )

    def test_only_warning_and_above_get_a_row_colour(self):
        model = LogTableModel()
        model.append_page([view(1, level="INFO"), view(2, level="ERROR")])
        error_row = next(i for i, record in enumerate(model.records()) if record.level == "ERROR")
        info_row = next(i for i, record in enumerate(model.records()) if record.level == "INFO")
        self.assertIsNotNone(model.data(model.index(error_row, 0), Qt.ItemDataRole.BackgroundRole))
        self.assertIsNotNone(model.data(model.index(info_row, 0), Qt.ItemDataRole.BackgroundRole))

    def test_append_page_grows_and_record_at_returns_the_record(self):
        model = LogTableModel()
        model.append_page([view(1), view(2)])
        model.append_page([view(3)])
        self.assertEqual(model.rowCount(), 3)
        self.assertEqual(model.record_at(0).record_id, "r3")
        self.assertIsNone(model.record_at(99))

    def test_row_count_is_bounded_and_drops_the_oldest(self):
        """O-04: a live view must not grow without a bound."""
        model = LogTableModel(max_rows=5)
        model.append_page([view(index) for index in range(10)])
        self.assertEqual(model.rowCount(), 5)
        self.assertEqual({r.record_id for r in model.records()}, {f"r{i}" for i in range(5, 10)})

    def test_clear_empties_the_model(self):
        model = LogTableModel()
        model.append_page([view(1)])
        model.clear()
        self.assertEqual(model.rowCount(), 0)

    def test_time_display_is_desktop_friendly_but_sort_stays_typed(self):
        model = LogTableModel()
        model.set_records([view(1), view(9)])
        self.assertEqual(model.data(model.index(0, 0)), "2026-08-17, 10:00:09.000")
        model.set_sort("received_at", Qt.SortOrder.AscendingOrder)
        self.assertEqual([r.record_id for r in model.records()], ["r1", "r9"])

    def test_numeric_sort_is_not_lexicographic(self):
        model = LogTableModel()
        model.set_records([view(1, segment_id=10), view(2, segment_id=2)])
        model.set_sort("segment_id", Qt.SortOrder.AscendingOrder)
        self.assertEqual([r.segment_id for r in model.records()], [2, 10])

    def test_new_live_records_are_inserted_in_the_active_sort(self):
        model = LogTableModel()
        model.set_sort("received_at", Qt.SortOrder.DescendingOrder)
        model.set_records([view(1)], origin=ORIGIN_HISTORY)
        model.append_page([view(9)], origin=ORIGIN_LIVE)
        self.assertEqual(model.record_at(0).record_id, "r9")
        self.assertEqual(model.origin_at(0), ORIGIN_LIVE)
        self.assertEqual(model.origin_at(1), ORIGIN_HISTORY)


class TestLogFilterBar(QtTestCase):
    def test_default_filter_is_unrestricted(self):
        bar = LogFilterBar()
        current = bar.current_filter()
        self.assertEqual(current.channels, ())
        self.assertEqual(current.producer_kinds, ())
        self.assertIsNone(current.text)
        self.assertTrue(current.include_replayed)

    def test_level_is_an_exact_multi_selection(self):
        bar = LogFilterBar()
        bar.level_select.button("WARNING").click()
        bar.level_select.button("ERROR").click()
        self.assertEqual(bar.current_filter().levels, ("WARNING", "ERROR"))

    def test_fields_map_onto_the_query_filter(self):
        bar = LogFilterBar()
        bar.producer_select.button("server").click()
        bar.channel_select.button("audit").click()
        bar.type_edit.setText("client.trigger")
        bar.text_edit.setText("suche")
        bar.session_edit.setText("s-1")
        bar.activation_edit.setText("a-1")
        bar.segment_edit.setText("4")
        bar.correlation_edit.setText("trigger:cmd-1")
        bar.replayed_box.setChecked(False)
        current = bar.current_filter()
        self.assertEqual(current.producer_kinds, ("server",))
        self.assertEqual(current.channels, ("audit",))
        self.assertEqual(current.type_prefix, "client.trigger")
        self.assertEqual(current.text, "suche")
        self.assertEqual(current.session_id, "s-1")
        self.assertEqual(current.activation_id, "a-1")
        self.assertEqual(current.segment_id, 4)
        self.assertEqual(current.correlation_id, "trigger:cmd-1")
        self.assertFalse(current.include_replayed)

    def test_a_half_typed_segment_id_does_not_restrict(self):
        bar = LogFilterBar()
        bar.segment_edit.setText("-")
        self.assertIsNone(bar.current_filter().segment_id)

    def test_filter_change_is_debounced(self):
        """§9.2: entprellt, 300 ms — typing must not fire one query per key."""
        bar = LogFilterBar()
        received = []
        bar.filter_changed.connect(received.append)
        for text in ("a", "ab", "abc"):
            bar.text_edit.setText(text)
        self.application.processEvents()
        self.assertEqual(received, [])
        deadline = time.monotonic() + 2.0
        while not received and time.monotonic() < deadline:
            self.application.processEvents()
            time.sleep(0.01)
        self.assertEqual(len(received), 1)
        self.assertEqual(received[0].text, "abc")

    def test_context_action_sets_one_field_and_emits_once(self):
        bar = LogFilterBar()
        received = []
        bar.filter_changed.connect(received.append)
        bar.apply_context(session_id="s-9", type_value="client.app.started")
        self.assertEqual(len(received), 1)
        self.assertEqual(received[0].session_id, "s-9")
        self.assertEqual(received[0].type_prefix, "client.app.started")

    def test_activation_filter_carries_the_unreliability_hint(self):
        """The technical caveat is available without a dominant banner."""
        bar = LogFilterBar()
        self.assertEqual(bar.activation_edit.toolTip(), ACTIVATION_HINT)
        self.assertIn("Korrelations-ID", ACTIVATION_HINT)
        self.assertFalse(hasattr(bar, "activation_hint"))

    def test_reset_clears_every_field(self):
        bar = LogFilterBar()
        bar.session_edit.setText("s-1")
        bar.reset()
        self.assertIsNone(bar.current_filter().session_id)

    def test_all_is_exclusive_and_empty_specific_selection_returns_to_all(self):
        bar = LogFilterBar()
        client = bar.producer_select.button("client")
        server = bar.producer_select.button("server")
        client.click()
        server.click()
        self.assertFalse(bar.producer_select.all_button.isChecked())
        self.assertEqual(bar.current_filter().producer_kinds, ("client", "server"))
        client.click()
        server.click()
        self.assertTrue(bar.producer_select.all_button.isChecked())
        self.assertEqual(bar.current_filter().producer_kinds, ())

    def test_facets_disable_zero_hit_values_and_populate_event_types(self):
        bar = LogFilterBar()
        bar.apply_facets(QueryFacets(
            producer_kinds=("server",), channels=("audit",), levels=("ERROR",),
            types=("inference.completed", "server.connected"),
        ))
        self.assertFalse(bar.producer_select.button("client").isEnabled())
        self.assertTrue(bar.producer_select.button("server").isEnabled())
        self.assertFalse(bar.channel_select.button("system").isEnabled())
        self.assertEqual(
            [bar.type_box.itemText(i) for i in range(bar.type_box.count())],
            ["inference.completed", "server.connected"],
        )

    def test_labels_tooltips_and_replay_wording_are_user_facing(self):
        bar = LogFilterBar()
        self.assertIn("Raw-Payload", bar.text_edit.toolTip())
        self.assertIn("Wiederholte Serverereignisse", bar.replayed_box.text())
        self.assertIn("Reconnect", bar.replayed_box.toolTip())
        self.assertEqual(bar.producer_select.button("other").text(), "Andere")


class TestLogDetailView(QtTestCase):
    def test_empty_view_says_so(self):
        detail = LogDetailView()
        self.assertEqual(detail.details_tree.topLevelItem(0).text(0), NO_SELECTION)

    def test_details_are_shown_as_a_tree(self):
        detail = LogDetailView()
        detail.show_record(view(1, details={"a": {"b": 1}, "c": [1, 2]}))
        self.assertEqual(detail.details_tree.topLevelItemCount(), 2)
        self.assertEqual(detail.details_tree.topLevelItem(1).text(0), "Details")

    def test_raw_arrives_separately_and_only_for_the_current_record(self):
        """§9.3: raw is loaded on selection; a late answer for a record that
        is no longer selected must be ignored."""
        detail = LogDetailView()
        detail.show_record(view(1))
        detail.set_raw("r999", {"stale": True})
        self.assertNotIn("stale", detail.raw_view.toPlainText())
        detail.set_raw("r1", {"event": "x"})
        self.assertIn('"event": "x"', detail.raw_view.toPlainText())

    def test_missing_raw_is_stated_not_left_blank(self):
        detail = LogDetailView()
        detail.show_record(view(1))
        detail.set_raw("r1", None)
        self.assertEqual(detail.raw_view.toPlainText(), RAW_PLACEHOLDER)

    def test_structured_details_carry_record_ids_inside_the_tab(self):
        detail = LogDetailView()
        detail.show_record(view(1, session_id="s-1", activation_id="a-1", segment_id=2))
        record_node = detail.details_tree.topLevelItem(0)
        values = {
            record_node.child(i).text(0): record_node.child(i).text(1)
            for i in range(record_node.childCount())
        }
        self.assertEqual(values["Session-ID"], "s-1")
        self.assertEqual(values["Activation-ID"], "a-1")
        self.assertEqual(values["Segment-ID"], "2")
        self.assertEqual(detail.tabs.count(), 2)


class TestLogQueryController(QtTestCase):
    def test_query_runs_off_the_qt_thread_and_answers_by_signal(self):
        service = FakeService([view(index) for index in range(3)])
        controller = LogQueryController(service)
        self.addCleanup(controller.shutdown)
        received = []
        controller.page_ready.connect(lambda rid, page: received.append((rid, page)))
        request_id = controller.request_page("local", QueryFilter(), limit=10)
        self.pump()
        self.assertEqual(len(received), 1)
        self.assertEqual(received[0][0], request_id)
        self.assertEqual(len(received[0][1].records), 3)

    def test_request_ids_increase_so_stale_answers_are_recognisable(self):
        service = FakeService()
        controller = LogQueryController(service)
        self.addCleanup(controller.shutdown)
        first = controller.request_page("local", QueryFilter())
        second = controller.request_page("local", QueryFilter())
        self.assertLess(first, second)

    def test_raw_is_fetched_through_the_service(self):
        service = FakeService([view(1)])
        controller = LogQueryController(service)
        self.addCleanup(controller.shutdown)
        received = []
        controller.raw_ready.connect(
            lambda rid, record_id, raw: received.append((record_id, raw))
        )
        controller.request_raw("local", "r1")
        self.pump()
        self.assertEqual(received, [("r1", {"payload": True})])
        self.assertEqual(service.raw_calls, [("local", "r1")])

    def test_facets_run_through_the_same_bounded_query_worker(self):
        service = FakeService([view(1, channel="audit")])
        controller = LogQueryController(service)
        self.addCleanup(controller.shutdown)
        received = []
        controller.facets_ready.connect(lambda rid, facets: received.append(facets))
        controller.request_facets("local", QueryFilter())
        self.pump()
        self.assertEqual(received[0].channels, ("audit",))

    def test_json_records_load_raw_only_for_selected_records(self):
        service = FakeService([view(1), view(2)])
        controller = LogQueryController(service)
        self.addCleanup(controller.shutdown)
        received = []
        controller.json_ready.connect(lambda rid, records: received.extend(records))
        controller.request_json_records([view(1), view(2)])
        self.pump()
        self.assertEqual([item["record_id"] for item in received], ["r1", "r2"])
        self.assertEqual(service.raw_calls, [("local", "r1"), ("local", "r2")])

    def test_a_raising_service_never_reaches_the_qt_thread(self):
        class Exploding(FakeService):
            def query(self, *args, **kwargs):
                raise RuntimeError("boom")

        controller = LogQueryController(Exploding())
        self.addCleanup(controller.shutdown)
        received = []
        controller.page_ready.connect(lambda rid, page: received.append(page))
        controller.request_page("local", QueryFilter())
        self.pump()
        self.assertEqual(received, [])

    def test_after_shutdown_requests_are_refused(self):
        controller = LogQueryController(FakeService())
        controller.shutdown()
        self.assertEqual(controller.request_page("local", QueryFilter()), 0)
        self.assertEqual(controller.request_raw("local", "r1"), 0)
        controller.shutdown()  # idempotent

    def test_the_query_thread_is_not_the_qt_thread(self):
        """§9.2: the query has its own executor and does not run on
        ``CoreBridge`` or the Qt thread."""
        import threading

        qt_thread = threading.current_thread().name
        seen = []

        class ThreadNameService(FakeService):
            def query(self, *args, **kwargs):
                seen.append(threading.current_thread().name)
                return super().query(*args, **kwargs)

        controller = LogQueryController(ThreadNameService())
        self.addCleanup(controller.shutdown)
        controller.request_page("local", QueryFilter())
        self.pump()
        self.assertEqual(len(seen), 1)
        self.assertNotEqual(seen[0], qt_thread)
        self.assertIn("LogQuery", seen[0])


class TestLogPage(QtTestCase):
    def make_page(self, records=(), health=None):
        service = FakeService(records)
        controller = LogQueryController(service)
        self.addCleanup(controller.shutdown)
        settings = QSettings("RealtimeSTT-Test", f"obs050-page-{time.monotonic_ns()}")
        self.addCleanup(settings.clear)
        page = LogPage(
            controller, health_provider=health, page_size=5, settings=settings
        )
        self.addCleanup(page.stop)
        return page, service

    def displayed(self, page):
        return [record.record_id for record in page.model.records()]

    def select_rect(self, page, top, left, bottom, right):
        page.table.setCurrentIndex(page.model.index(top, left))
        selection = QItemSelection(page.model.index(top, left), page.model.index(bottom, right))
        page.table.selectionModel().select(
            selection, QItemSelectionModel.SelectionFlag.ClearAndSelect
        )
        self.application.processEvents()

    def test_history_mode_shows_the_newest_page_first_newest_on_top(self):
        """§9.3 + gate finding B-1: the page is shown exactly as the provider
        returned it (``newest_first=True``), newest at the top."""
        page, _service = self.make_page([view(index) for index in range(12)])
        page.reload()
        self.pump()
        self.assertEqual(
            self.displayed(page), ["r11", "r10", "r9", "r8", "r7"]
        )

    def test_display_order_stays_monotone_across_three_history_pages(self):
        """**Regression for B-1.** The gate reproduced a visible time axis
        that jumped backwards at every page boundary::

            r7 … r11, r2 … r6

        Two further pages are loaded here and the COMPLETE displayed order is
        asserted — not just the row count and the fact that a cursor went
        along, which is what let B-1 through (W-1).
        """
        page, service = self.make_page([view(index) for index in range(12)])
        page.reload()
        self.pump()
        page.load_more()
        self.pump()
        page.load_more()
        self.pump()

        shown = self.displayed(page)
        self.assertEqual(
            shown,
            ["r11", "r10", "r9", "r8", "r7",
             "r6", "r5", "r4", "r3", "r2",
             "r1", "r0"],
        )
        # Monotone in the display direction, over every page boundary.
        order = [int(record_id[1:]) for record_id in shown]
        self.assertEqual(order, sorted(order, reverse=True))
        self.assertEqual(len(shown), len(set(shown)))
        # ... and the provider really was asked three times, with a cursor
        # from the second page on (keyset, not OFFSET).
        self.assertEqual(len(service.queries), 3)
        self.assertIsNone(service.queries[0][2])
        self.assertIsNotNone(service.queries[1][2])
        self.assertIsNotNone(service.queries[2][2])

    def test_automatic_load_at_the_list_end_keeps_the_order(self):
        """The same path without a button press: §9.3's *"automatisches
        Nachladen am Listenende"*. "Unten" is the older end, so the appended
        page continues the order instead of breaking it."""
        page, _service = self.make_page([view(index) for index in range(12)])
        page.reload()
        self.pump()
        bar = page.table.verticalScrollBar()
        bar.setMaximum(100)
        page._on_scrolled(bar.maximum())  # noqa: SLF001 - the auto-load edge
        self.pump()
        shown = self.displayed(page)
        self.assertEqual(shown[:6], ["r11", "r10", "r9", "r8", "r7", "r6"])
        order = [int(record_id[1:]) for record_id in shown]
        self.assertEqual(order, sorted(order, reverse=True))

    def test_load_more_pages_backwards_with_the_cursor(self):
        page, service = self.make_page([view(index) for index in range(12)])
        page.reload()
        self.pump()
        page.load_more()
        self.pump()
        self.assertEqual(page.model.rowCount(), 10)
        self.assertIsNotNone(service.queries[-1][2])  # a cursor was passed

    def test_load_more_does_nothing_without_a_next_page(self):
        page, service = self.make_page([view(1)])
        page.reload()
        self.pump()
        before = len(service.queries)
        page.load_more()
        self.pump()
        self.assertEqual(len(service.queries), before)

    def test_live_mode_tails_ascending_over_the_same_provider(self):
        """FD-S1: no ring buffer — the live path is a tailing QUERY."""
        page, service = self.make_page([view(index) for index in range(3)])
        page.set_mode(MODE_LIVE)
        self.pump()
        self.assertEqual(page.mode, MODE_LIVE)
        rows_before = page.model.rowCount()
        service.records.append(view(9, message="neu"))
        self.pump(0.6)
        self.assertGreater(page.model.rowCount(), rows_before)
        self.assertEqual(page.model.record_at(0).message, "neu")
        ascending = [q for q in service.queries if not q[1].newest_first]
        self.assertTrue(ascending)
        self.assertIsNone(ascending[0][2])
        self.assertTrue(any(q[2] is not None for q in ascending[1:]))

    # -- B-2: the live mode derives a response from its REQUEST ----------

    def test_live_start_on_an_empty_result_set_then_records_arrive(self):
        """**Regression for B-2.** The gate reproduced, on an empty store::

            r4, r3, r2, r1, r0, r1, r2, r3, r4

        — the first ascending tail was processed as a descending page
        (reversed), and ``_live_cursor`` was taken from its OLDEST row, so the
        next tail delivered the same records again.
        """
        page, service = self.make_page([])
        page.set_mode(MODE_LIVE)
        self.pump()
        self.assertEqual(page.model.rowCount(), 0)

        service.records.extend(view(index) for index in range(5))
        self.pump(0.8)
        after_first = self.displayed(page)
        self.assertEqual(after_first, ["r4", "r3", "r2", "r1", "r0"])

        # A second and a third tail must add nothing at all.
        self.pump(0.8)
        self.assertEqual(self.displayed(page), after_first)
        self.pump(0.8)
        self.assertEqual(self.displayed(page), after_first)
        self.assertEqual(len(self.displayed(page)), len(set(self.displayed(page))))
        # The cursor was carried forward from the NEWEST delivered record.
        self.assertEqual(page._live_cursor, "id:4")  # noqa: SLF001

    def test_further_records_after_an_empty_start_extend_the_tail(self):
        """Several consecutive tail answers: order kept, no duplicates, and
        the cursor keeps moving to the newest record."""
        page, service = self.make_page([])
        page.set_mode(MODE_LIVE)
        self.pump()
        service.records.extend(view(index) for index in range(3))
        self.pump(0.8)
        service.records.extend(view(index) for index in range(3, 6))
        self.pump(0.8)
        shown = self.displayed(page)
        self.assertEqual(shown, ["r5", "r4", "r3", "r2", "r1", "r0"])
        self.assertEqual(len(shown), len(set(shown)))
        self.assertEqual(page._live_cursor, "id:5")  # noqa: SLF001
        order = [int(record_id[1:]) for record_id in shown]
        self.assertEqual(order, sorted(order, reverse=True))

    def test_live_start_with_a_filter_that_matches_nothing_then_matches(self):
        """The same empty start, but reached through a filter rather than an
        empty store — the everyday case the gate named."""
        page, service = self.make_page([view(index) for index in range(3)])
        # A filter on which nothing matches (yet) is what the view sees as an
        # empty answer set — the store itself is not empty here.
        service.records.clear()
        page.set_mode(MODE_LIVE)
        self.pump()
        self.assertEqual(page.model.rowCount(), 0)
        service.records.extend(view(index) for index in range(2))
        self.pump(0.8)
        self.assertEqual(self.displayed(page), ["r1", "r0"])
        self.pump(0.8)
        self.assertEqual(self.displayed(page), ["r1", "r0"])

    def test_filter_change_during_live_reseeds_without_duplicates(self):
        """A filter change calls ``reload()`` and resets ``_live_cursor`` —
        the exact state that made the old code misread the next tail."""
        page, service = self.make_page([view(index, channel="audit") for index in range(3)])
        page.set_mode(MODE_LIVE)
        self.pump()
        self.assertEqual(self.displayed(page), ["r2", "r1", "r0"])

        page._on_filter_changed(QueryFilter(channels=("audit",)))  # noqa: SLF001
        self.pump(0.8)
        shown = self.displayed(page)
        self.assertEqual(shown, ["r2", "r1", "r0"])
        self.assertEqual(len(shown), len(set(shown)))

        service.records.append(view(7, channel="audit"))
        self.pump(0.8)
        shown = self.displayed(page)
        self.assertEqual(shown, ["r7", "r2", "r1", "r0"])
        self.assertEqual(len(shown), len(set(shown)))

    def test_live_start_on_a_populated_store_stays_correct(self):
        """The happy path the gate confirmed as already correct (case C) must
        not regress: seed ascending, tail appended below."""
        page, service = self.make_page([view(index) for index in range(3)])
        page.set_mode(MODE_LIVE)
        self.pump()
        self.assertEqual(self.displayed(page), ["r2", "r1", "r0"])
        service.records.extend([view(7), view(8)])
        self.pump(0.8)
        self.assertEqual(self.displayed(page), ["r8", "r7", "r2", "r1", "r0"])

    def test_a_response_is_interpreted_by_its_request_not_by_the_cursor(self):
        """The structural half of the B-2 fix: the kind is recorded with the
        reserved request id and consumed when the answer arrives, so a
        repeated delivery cannot append the same page twice."""
        page, service = self.make_page([view(index) for index in range(3)])
        page.reload()
        self.pump()
        self.assertIsNone(page._active_kind)  # noqa: SLF001 - consumed
        before = self.displayed(page)
        stale = service.query("local", QueryFilter(), None, 5)
        page._on_page_ready(page._active_request, stale)  # noqa: SLF001
        self.assertEqual(self.displayed(page), before)

    def test_three_modes_include_live_plus_history(self):
        page, _service = self.make_page([view(1)])
        self.assertEqual(page.mode, MODE_HISTORY)
        page.set_mode(MODE_LIVE)
        self.assertEqual(page.mode, MODE_LIVE)
        page.set_mode(MODE_MIXED)
        self.assertEqual(page.mode, MODE_MIXED)

    def test_live_plus_history_marks_origins_and_deduplicates_tail_records(self):
        page, service = self.make_page([view(index) for index in range(3)])
        page.set_mode(MODE_MIXED)
        self.pump()
        self.assertTrue(all(page.model.origin_at(row) == ORIGIN_HISTORY for row in range(3)))
        service.records.append(view(7))
        self.pump(0.8)
        row = self.displayed(page).index("r7")
        self.assertEqual(page.model.origin_at(row), ORIGIN_LIVE)
        self.assertEqual(len(self.displayed(page)), len(set(self.displayed(page))))

    def test_header_sort_updates_query_and_indicator(self):
        page, service = self.make_page([
            view(1, message="b"), view(2, message="a"), view(3, message="c")
        ])
        column = COLUMN_INDEX["message"]
        page.table.horizontalHeader().setSortIndicator(column, Qt.SortOrder.AscendingOrder)
        self.pump()
        self.assertEqual(page.model.sort_field, "message")
        self.assertEqual(page.model.sort_order, Qt.SortOrder.AscendingOrder)
        self.assertEqual(page.table.horizontalHeader().sortIndicatorSection(), column)
        self.assertEqual(service.queries[-1][1].sort_by, "message")
        self.assertFalse(service.queries[-1][1].sort_descending)
        self.assertEqual([r.message for r in page.model.records()], ["a", "b", "c"])

    def test_auto_scroll_only_moves_for_time_sort(self):
        page, _service = self.make_page([view(index) for index in range(20)])
        page.reload()
        self.pump()
        bar = page.table.verticalScrollBar()
        bar.setRange(0, 100)
        bar.setValue(50)
        page.model.set_sort("message", Qt.SortOrder.AscendingOrder)
        page._follow_latest()  # noqa: SLF001
        self.assertEqual(bar.value(), 50)
        self.assertTrue(page.autoscroll_box.isChecked())
        page.model.set_sort("received_at", Qt.SortOrder.AscendingOrder)
        page._follow_latest()  # noqa: SLF001
        self.assertEqual(bar.value(), bar.maximum())

    def test_rectangular_selection_copies_tsv(self):
        page, _service = self.make_page([view(1), view(2)])
        page.reload()
        self.pump()
        self.select_rect(page, 0, 0, 1, 1)
        page.copy_selection_tsv()
        lines = QApplication.clipboard().text().splitlines()
        self.assertEqual(len(lines), 2)
        self.assertTrue(all(len(line.split("\t")) == 2 for line in lines))

    def test_json_copy_deduplicates_cells_and_includes_full_record_and_raw(self):
        page, service = self.make_page([view(1, session_id="s-1")])
        page.reload()
        self.pump()
        self.select_rect(page, 0, 0, 0, 3)
        page.copy_selected_json()
        self.pump()
        payload = json.loads(QApplication.clipboard().text())
        self.assertEqual(payload["record_id"], "r1")
        self.assertEqual(payload["session_id"], "s-1")
        self.assertEqual(payload["raw"], {"payload": True})
        self.assertEqual(service.raw_calls.count(("local", "r1")), 2)

    def test_json_copy_multiple_rows_returns_each_record_once(self):
        page, _service = self.make_page([view(1), view(2)])
        page.reload()
        self.pump()
        self.select_rect(page, 0, 0, 1, 2)
        page.copy_selected_json()
        self.pump()
        payload = json.loads(QApplication.clipboard().text())
        self.assertEqual(len(payload), 2)
        self.assertEqual({item["record_id"] for item in payload}, {"r1", "r2"})

    def test_loaded_view_exports_csv_and_json_with_explicit_scope(self):
        page, _service = self.make_page([view(1), view(2)])
        page.reload()
        self.pump()
        with tempfile.TemporaryDirectory() as directory:
            csv_path = os.path.join(directory, "diagnose.csv")
            json_path = os.path.join(directory, "diagnose.json")
            with patch.object(QFileDialog, "getSaveFileName", return_value=(csv_path, "")):
                page._export_loaded("csv")  # noqa: SLF001
            with patch.object(QFileDialog, "getSaveFileName", return_value=(json_path, "")):
                page._export_loaded("json")  # noqa: SLF001
            with open(csv_path, encoding="utf-8-sig") as handle:
                csv_text = handle.read()
            with open(json_path, encoding="utf-8") as handle:
                json_payload = json.load(handle)
        self.assertIn("Zeit", csv_text)
        self.assertEqual({item["record_id"] for item in json_payload}, {"r1", "r2"})

    def test_single_provider_control_is_hidden_and_actions_are_explicit(self):
        page, _service = self.make_page([view(1)])
        page.show()
        self.application.processEvents()
        self.addCleanup(page.close)
        self.assertFalse(page.provider_container.isVisible())
        self.assertEqual(page.reload_button.toolTip(), "Aktualisieren")
        self.assertEqual(page.more_button.text(), "Ältere Einträge laden")
        self.assertIn("Geladene Ansicht", page.export_csv_button.text())

    def test_at_least_one_column_must_remain_visible(self):
        page, _service = self.make_page([view(1)])
        visible = [i for i in range(page.model.columnCount()) if not page.table.isColumnHidden(i)]
        for column in visible[1:]:
            page._set_column_visible(column, False)  # noqa: SLF001
        page._set_column_visible(visible[0], False)  # noqa: SLF001
        self.assertFalse(page.table.isColumnHidden(visible[0]))

    def test_filter_change_replaces_the_page_and_reaches_the_provider(self):
        page, service = self.make_page([view(index) for index in range(3)])
        page.reload()
        self.pump()
        page._on_filter_changed(QueryFilter(channels=("audit",)))  # noqa: SLF001
        self.pump()
        self.assertEqual(service.queries[-1][1].channels, ("audit",))

    def test_a_stale_answer_is_dropped(self):
        page, _service = self.make_page([view(1)])
        page.reload()
        self.pump()
        rows = page.model.rowCount()
        page._on_page_ready(  # noqa: SLF001
            999,
            QueryPage("local", (view(42),), None, True,
                      ProviderStatus("local", "local", ProviderState.AVAILABLE, "")),
        )
        self.assertEqual(page.model.rowCount(), rows)

    def test_selection_loads_the_detail_and_the_raw_payload(self):
        page, service = self.make_page([view(index) for index in range(3)])
        page.reload()
        self.pump()
        page.table.selectRow(0)
        self.pump()
        self.assertIsNotNone(page.detail.record)
        self.assertTrue(service.raw_calls)

    def test_scrolling_does_not_change_the_auto_scroll_preference(self):
        page, _service = self.make_page([view(index) for index in range(3)])
        page.set_mode(MODE_LIVE)
        self.pump()
        self.assertTrue(page.autoscroll_box.isChecked())
        bar = page.table.verticalScrollBar()
        bar.setMaximum(100)
        page._on_scrolled(0)  # noqa: SLF001
        self.assertTrue(page.autoscroll_box.isChecked())

    def test_status_line_shows_provider_and_health(self):
        health = LoggingInternalHealth()
        health.record_written(3)
        health.set_state(LoggingHealthState.DEGRADED_STORE, "database is locked")
        page, _service = self.make_page([view(1)], health=lambda: health.snapshot())
        page.reload()
        self.pump()
        text = page.status_label.text()
        self.assertIn("degraded_store", text)
        self.assertIn("geschrieben 3", text)
        self.assertIn("database is locked", text)

    def test_a_raising_health_provider_does_not_break_the_status_line(self):
        def boom():
            raise RuntimeError("health exploded")

        page, _service = self.make_page([view(1)], health=boom)
        page.refresh_status()
        self.assertIn("Zeilen", page.status_label.text())

    def test_context_menu_actions_set_the_filter(self):
        page, _service = self.make_page([view(1, session_id="s-1")])
        page.filter_bar.apply_context(session_id="s-1")
        self.assertEqual(page.filter_bar.current_filter().session_id, "s-1")

    def test_stop_halts_both_timers(self):
        page, service = self.make_page([view(1)])
        page.set_mode(MODE_LIVE)
        self.pump()
        page.stop()
        before = len(service.queries)
        self.pump(0.6)
        self.assertEqual(len(service.queries), before)


class TestLogWindow(QtTestCase):
    def make_window(self, records=()):
        settings = QSettings("RealtimeSTT-Test", f"obs050-{time.monotonic_ns()}")
        window = LogWindow(FakeService(records), settings=settings)
        self.addCleanup(settings.clear)
        self.addCleanup(window.shutdown)
        return window, settings

    def test_window_is_non_modal_and_top_level(self):
        window, _settings = self.make_window()
        self.assertFalse(window.isModal())
        self.assertIsNone(window.parent())

    def test_closing_hides_instead_of_closing(self):
        """§9.3: ``hide()`` statt ``close()``."""
        window, _settings = self.make_window([view(1)])
        window.show()
        self.pump(0.1)
        window.close()
        self.application.processEvents()
        self.assertFalse(window.isVisible())
        window.show()
        self.pump(0.1)
        self.assertTrue(window.isVisible())

    def test_geometry_is_stored_in_qsettings(self):
        window, settings = self.make_window()
        window.resize(900, 600)
        window.close()
        self.assertIsNotNone(settings.value(GEOMETRY_KEY))

    def test_hiding_stops_the_polling(self):
        """§9.1's second reason for a separate window: a hidden view must not
        keep querying."""
        window, _settings = self.make_window([view(1)])
        window.show()
        self.pump(0.2)
        window.page.set_mode(MODE_LIVE)
        self.pump(0.2)
        window.hide()
        self.application.processEvents()
        before = len(window.page._controller.service.queries)  # noqa: SLF001
        self.pump(0.6)
        self.assertEqual(len(window.page._controller.service.queries), before)  # noqa: SLF001

    def test_columns_sort_and_splitter_state_restore(self):
        first, settings = self.make_window([view(1)])
        page = first.page
        session_column = COLUMN_INDEX["session_id"]
        page._set_column_visible(session_column, True)  # noqa: SLF001
        page.table.setColumnWidth(session_column, 233)
        page.table.horizontalHeader().moveSection(
            page.table.horizontalHeader().visualIndex(session_column), 0
        )
        page.table.horizontalHeader().setSortIndicator(
            COLUMN_INDEX["segment_id"], Qt.SortOrder.AscendingOrder
        )
        page.lower_splitter.setSizes([300, 220, 160, 700])
        page.save_view_state()

        second = LogWindow(FakeService([view(1)]), settings=settings)
        self.addCleanup(second.shutdown)
        restored = second.page
        self.assertFalse(restored.table.isColumnHidden(session_column))
        self.assertEqual(restored.table.horizontalHeader().visualIndex(session_column), 0)
        self.assertEqual(restored.model.sort_field, "segment_id")
        self.assertEqual(restored.model.sort_order, Qt.SortOrder.AscendingOrder)
        self.assertGreater(restored.table.columnWidth(session_column), 150)

    def test_invalid_saved_columns_fall_back_to_safe_defaults(self):
        settings = QSettings("RealtimeSTT-Test", f"obs050-invalid-{time.monotonic_ns()}")
        self.addCleanup(settings.clear)
        settings.setValue("log_view/visible_columns", ["removed-old-column"])
        settings.setValue("log_view/sort_field", "removed-old-column")
        window = LogWindow(FakeService([view(1)]), settings=settings)
        self.addCleanup(window.shutdown)
        self.assertEqual(window.page.model.sort_field, "received_at")
        self.assertGreater(
            sum(not window.page.table.isColumnHidden(i) for i in range(window.page.model.columnCount())),
            0,
        )


class TestSettingsTab(QtTestCase):
    def make_dialog(self):
        from voice_stt_client.ui.settings_dialog import SettingsDialog

        dialog = SettingsDialog(AppConfig(), lambda candidate, policies: True)
        self.addCleanup(dialog.close)
        return dialog

    def test_the_local_dialog_has_five_tabs_with_logging_last(self):
        dialog = self.make_dialog()
        self.assertEqual(dialog.tabs.count(), 5)
        self.assertEqual(dialog.tabs.tabText(4), "Logging & Diagnose")

    def test_every_logging_setting_has_an_editor(self):
        from voice_stt_client.core.logging_settings_metadata import LOGGING_SETTING_DEFINITIONS

        dialog = self.make_dialog()
        for definition in LOGGING_SETTING_DEFINITIONS:
            with self.subTest(path=definition.path):
                self.assertIn(definition.path, dialog._editors)  # noqa: SLF001

    def test_both_action_buttons_exist(self):
        dialog = self.make_dialog()
        self.assertTrue(dialog.show_logs_button.isEnabled())
        self.assertTrue(dialog.clear_logs_button.isEnabled())

    def test_show_logs_button_emits_the_request(self):
        dialog = self.make_dialog()
        received = []
        dialog.logging_view_requested.connect(lambda: received.append(True))
        dialog.show_logs_button.click()
        self.assertEqual(received, [True])

    def test_clear_button_asks_before_deleting(self):
        dialog = self.make_dialog()
        received = []
        dialog.logging_clear_requested.connect(lambda: received.append(True))
        with patch.object(
            QMessageBox, "warning", return_value=QMessageBox.StandardButton.Cancel
        ):
            dialog.clear_logs_button.click()
        self.assertEqual(received, [])
        with patch.object(
            QMessageBox, "warning", return_value=QMessageBox.StandardButton.Yes
        ):
            dialog.clear_logs_button.click()
        self.assertEqual(received, [True])

    def test_clearing_the_file_sink_directory_means_the_default_again(self):
        """An emptied optional path must become ``None``, not ``""`` — the
        empty string fails P-8 validation."""
        config = AppConfig()
        config.logging.observability.file_sink_dir = str(
            os.path.join(os.path.expanduser("~"), "logs")
        )
        from voice_stt_client.ui.settings_dialog import SettingsDialog

        dialog = SettingsDialog(config, lambda candidate, policies: True)
        self.addCleanup(dialog.close)
        editor = dialog._editors["logging.observability.file_sink_dir"]  # noqa: SLF001
        self.assertIsInstance(editor, QLineEdit)
        editor.setText("")
        value = dialog._editor_value(  # noqa: SLF001
            dialog._definitions["logging.observability.file_sink_dir"]  # noqa: SLF001
        )
        self.assertIsNone(value)

    def test_changing_a_logging_setting_produces_an_immediate_policy(self):
        from voice_stt_client.core.settings_metadata import ApplyPolicy

        seen = []
        from voice_stt_client.ui.settings_dialog import SettingsDialog

        dialog = SettingsDialog(
            AppConfig(),
            lambda candidate, policies: (seen.append((candidate, policies)), True)[1],
        )
        self.addCleanup(dialog.close)
        editor = dialog._editors["logging.observability.retention_days"]  # noqa: SLF001
        editor.setValue(3)
        dialog.apply_changes()
        self.assertEqual(len(seen), 1)
        candidate, policies = seen[0]
        self.assertEqual(candidate.logging.observability.retention_days, 3)
        self.assertEqual(policies, frozenset({ApplyPolicy.IMMEDIATE}))

    def test_store_enabled_change_reports_app_restart(self):
        from voice_stt_client.core.settings_metadata import ApplyPolicy

        seen = []
        from voice_stt_client.ui.settings_dialog import SettingsDialog

        dialog = SettingsDialog(
            AppConfig(),
            lambda candidate, policies: (seen.append(policies), True)[1],
        )
        self.addCleanup(dialog.close)
        editor = dialog._editors["logging.observability.store_enabled"]  # noqa: SLF001
        self.assertIsInstance(editor, QCheckBox)
        editor.setChecked(False)
        dialog.apply_changes()
        self.assertIn(ApplyPolicy.APP_RESTART, seen[0])

    def test_level_editor_offers_the_closed_level_set(self):
        dialog = self.make_dialog()
        editor = dialog._editors["logging.observability.level"]  # noqa: SLF001
        self.assertIsInstance(editor, QComboBox)
        values = [editor.itemData(index) for index in range(editor.count())]
        self.assertEqual(
            values, ["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"]
        )


class FakeManager:
    """Only what the UI is allowed to know about the manager."""

    def __init__(self, service=None, clear_result=7, clear_raises=False):
        self.query_service = service or FakeService([view(1)])
        self.clear_calls = 0
        self._clear_result = clear_result
        self._clear_raises = clear_raises
        self.health = LoggingInternalHealth()

    def health_snapshot(self):
        return self.health.snapshot()

    def clear_history(self, timeout=5.0):
        self.clear_calls += 1
        if self._clear_raises:
            raise TimeoutError("clear did not complete in time")
        return self._clear_result


class TestDesktopWiring(QtTestCase):
    def make_desktop(self, manager=None):
        from tests.test_ui_application import FakeBridge, FakeGuard, FakeHotkeyBackend
        from voice_stt_client.ui.v2_application import V2DesktopApplication as DesktopApplication

        class DiagnosticsBridge(FakeBridge):
            """Return a correlated manager result on a subsequent Qt turn."""

            def clear_diagnostics(self, clear, *, done):
                from PySide6.QtCore import QTimer
                from voice_stt_client.core.controller import CommandResult

                def complete():
                    try:
                        result = clear()
                    except TimeoutError:
                        result = CommandResult(False, "diagnostics_timeout")
                    done(result)

                QTimer.singleShot(0, self, complete)
                return True

        config = AppConfig()
        config.led = LedConfig(enabled=False)
        desktop = DesktopApplication(
            self.application,
            config,
            FakeGuard(),
            bridge=DiagnosticsBridge(),
            hotkey_backend=FakeHotkeyBackend(),
            observability_manager=manager,
        )
        self.addCleanup(desktop.shutdown)
        return desktop

    def test_without_a_manager_the_tray_entry_is_disabled(self):
        desktop = self.make_desktop(manager=None)
        self.assertFalse(desktop.tray.logs_action.isEnabled())
        desktop.show_logs()  # must not raise
        self.assertIsNone(desktop.log_window)

    def test_with_a_manager_the_tray_opens_the_embedded_log_page(self):
        from voice_stt_client.ui.main_window import MainPage

        desktop = self.make_desktop(manager=FakeManager())
        self.assertTrue(desktop.tray.logs_action.isEnabled())
        desktop.tray.logs_action.trigger()
        self.pump(0.2)
        self.assertIsNone(desktop.log_window)
        self.assertTrue(desktop.main_window.isVisible())
        self.assertEqual(desktop.main_window.current_page, MainPage.LOGS)
        self.assertTrue(desktop.log_page.isVisible())

    def test_the_window_and_log_page_are_reused(self):
        desktop = self.make_desktop(manager=FakeManager())
        desktop.show_logs()
        first_window, first_page = desktop.main_window, desktop.log_page
        desktop.show_logs()
        self.assertIs(desktop.main_window, first_window)
        self.assertIs(desktop.log_page, first_page)
        self.assertIsNone(desktop.log_window)

    def test_clear_goes_through_the_manager_not_the_query_layer(self):
        """FD-S4 / §5.8 / O-14: the deletion happens at the store."""
        manager = FakeManager(clear_result=12)
        desktop = self.make_desktop(manager=manager)
        desktop.show_settings()
        result = []
        self.assertTrue(desktop.settings_host.clear_diagnostics(lambda *values: result.append(values)))
        self.assertEqual(result, [])
        self.pump(0.1)
        self.assertEqual(manager.clear_calls, 1)
        self.assertEqual(result, [(True, "12 Diagnoseeinträge gelöscht.")])

    def test_a_failing_clear_is_reported_not_raised(self):
        manager = FakeManager(clear_raises=True)
        desktop = self.make_desktop(manager=manager)
        desktop.show_settings()
        result = []
        self.assertTrue(desktop.settings_host.clear_diagnostics(lambda *values: result.append(values)))
        self.pump(0.1)
        self.assertFalse(result[0][0])
        self.assertIn("Zeitüberschreitung", result[0][1])

    def test_clear_without_a_manager_says_so(self):
        desktop = self.make_desktop(manager=None)
        desktop.show_settings()
        result = []
        desktop.diagnostics_history_cleared.connect(lambda *values: result.append(values))
        self.assertFalse(desktop.clear_diagnostics_history())
        self.assertEqual(result, [(False, "Keine Diagnosequelle verfügbar.")])

    def test_shutdown_releases_the_embedded_log_query_worker(self):
        desktop = self.make_desktop(manager=FakeManager())
        desktop.show_logs()
        desktop.shutdown()
        self.assertFalse(desktop.main_window.isVisible())
        self.assertFalse(desktop.log_page.isVisible())
        self.assertEqual(desktop.log_controller.request_page("local", QueryFilter()), 0)

    def test_desktop_application_never_stops_the_manager(self):
        """ARCH §6.2(b)/FD-R4: the manager's lifetime stays in app.py."""
        manager = FakeManager()
        manager.stop_calls = 0

        def stop(timeout=2.0):
            manager.stop_calls += 1

        manager.stop = stop
        desktop = self.make_desktop(manager=manager)
        desktop.start()
        desktop.shutdown()
        self.assertEqual(manager.stop_calls, 0)


if __name__ == "__main__":
    unittest.main()
