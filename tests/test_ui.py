import os
import sys
import tempfile
import unittest
from unittest.mock import patch

from paintwatch.domain import Snapshot, parse_ref
from paintwatch.platform import SecretStore
from paintwatch.store import Store


@unittest.skipUnless(
    sys.platform == "win32" or os.getenv("DISPLAY"), "Graphical desktop required"
)
class WindowTests(unittest.TestCase):
    def setUp(self):
        from paintwatch.ui import Window

        self.temp = tempfile.TemporaryDirectory()
        self.store = Store(self.temp.name)
        self.window = Window(self.store, SecretStore(self.temp.name), smoke=True)
        self.window.root.withdraw()

    def tearDown(self):
        self.window.root.destroy()
        self.temp.cleanup()

    def test_product_dialog_add_filter_edit_and_tag_selection(self):
        from paintwatch.ui import ProductDialog

        dialog = ProductDialog(self.window)
        dialog.urls.insert("1.0", "https://www.ozon.ru/product/196525150/")
        with patch("paintwatch.ui.messagebox.askyesno", return_value=True):
            dialog.save()
        product = self.store.products()[0]
        pid = str(product["id"])
        self.assertEqual(self.window.tree.get_children(), (pid,))
        self.window.tree.selection_set(pid)
        self.window.show_details()
        self.assertIn("196525150", self.window.details.get())
        dialog = ProductDialog(self.window, product)
        dialog.name.set("Моя краска")
        dialog.threshold.set("600")
        dialog.save()
        self.assertEqual(self.store.product(product["id"])["threshold"], 60000)
        self.window.search.set("нет такого товара")
        self.assertEqual(self.window.tree.get_children(), ())
        self.window.search.set("краска")
        self.assertEqual(self.window.tree.get_children(), (pid,))
        self.window.tags_tree.selection_set("#arton")
        self.window.refresh()
        self.assertEqual(self.window.tags_tree.selection(), ("#arton",))
        self.window.root.update()

    def test_pause_persists_and_settings_do_not_start_monitoring(self):
        self.store.add([parse_ref("196525150", "ozon")], "Краска", "#arton")
        self.window.refresh()
        pid = str(self.store.products()[0]["id"])
        self.window.tree.selection_set(pid)
        self.window.pause()
        self.assertFalse(self.store.product(int(pid))["enabled"])
        self.window.chat.set("-100123")
        self.window.interval.set("20")
        self.assertTrue(self.window.auto_open_chrome.get())
        self.window.auto_open_chrome.set(False)
        with patch("paintwatch.ui.autostart"):
            self.window.save_settings()
        self.assertEqual(self.store.setting("interval"), "20")
        self.assertEqual(self.store.setting("auto_open_chrome"), "0")
        self.assertEqual(self.store.setting("monitoring", "0"), "0")

    def test_site_shortcuts_work_without_selection_and_ignore_the_selected_market(self):
        with patch.object(self.window, "submit") as submit:
            for key, button in self.window.verification_buttons.items():
                button.invoke()
                submit.assert_called_once_with(*key)
                submit.reset_mock()
            self.assertEqual(len(self.window.verification_buttons), 4)
            self.store.add([parse_ref("123", "wb")], "Paint", "#arton")
            self.window.refresh()
            self.window.tree.selection_set(self.window.tree.get_children()[0])
            self.window.verification_buttons["open_site", "ozon"].invoke()
            submit.assert_called_once_with("open_site", "ozon")

    def test_single_check_uses_the_selected_product(self):
        self.store.add(
            [parse_ref("123", "wb"), parse_ref("456", "wb")], "Краска", "#arton"
        )
        self.window.refresh()
        self.window.check()
        self.assertEqual(self.window.bridge.status()["manual"], 0)

        pid = self.store.products()[0]["id"]
        self.window.tree.selection_set(str(pid))
        self.window.check()
        self.assertEqual(self.window.bridge.status()["manual"], 1)
        self.assertEqual(self.window.bridge.job()["id"], pid)

    def test_explicit_paste_and_russian_layout_replace_selection_once(self):
        from types import SimpleNamespace
        from paintwatch.ui import ProductDialog

        dialog = ProductDialog(self.window)
        text = "https://www.ozon.ru/product/196525150/\nhttps://www.wildberries.ru/catalog/29220564/detail.aspx"
        dialog.urls.clipboard_clear()
        dialog.urls.clipboard_append(text)
        dialog.paste_button.invoke()
        self.assertEqual(dialog.urls.get("1.0", "end-1c"), text)
        dialog.clipboard.select_all()
        dialog.clipboard.platform = "win32"
        result = dialog.clipboard.on_key(
            SimpleNamespace(state=4, keycode=86, keysym="Cyrillic_em")
        )
        self.assertEqual(result, "break")
        self.assertEqual(dialog.urls.get("1.0", "end-1c"), text)
        with patch("paintwatch.ui.messagebox.askyesno", return_value=True):
            dialog.save()
        self.assertEqual(len(self.store.products()), 2)
        self.window.root.clipboard_clear()

    def test_paste_in_entry_and_empty_clipboard_leave_existing_text(self):
        from tkinter import ttk
        from paintwatch.clipboard import ClipboardActions

        entry = ttk.Entry(self.window.root)
        actions = ClipboardActions(entry)
        entry.insert(0, "старое")
        actions.select_all()
        entry.clipboard_clear()
        entry.clipboard_append("новое")
        actions.menu.invoke(0)
        self.assertEqual(entry.get(), "новое")
        entry.clipboard_clear()
        with patch("paintwatch.clipboard.messagebox.showinfo") as info:
            actions.paste()
        info.assert_called_once()
        self.assertEqual(entry.get(), "новое")

    def test_drag_and_resize_columns_then_restore_saved_layout(self):
        from paintwatch.table import Table
        from tkinter import ttk

        w = self.window
        w.root.geometry("1020x650")
        w.root.deiconify()
        w.root.update()
        tree = w.tree
        self.assertTrue(w.enable_button.winfo_ismapped())

        def drag(start, end):
            for event, x in (
                ("<ButtonPress-1>", start),
                ("<B1-Motion>", end),
                ("<ButtonRelease-1>", end),
            ):
                tree.event_generate(event, x=x, y=10)
                w.root.update()

        def position(key, region):
            column = f"#{tree.order.index(key) + 1}"
            return next(
                x
                for x in range(5, tree.winfo_width())
                if tree.identify_region(x, 10) == region
                and tree.identify_column(x) == column
            )

        with patch("paintwatch.ui.ProductDialog") as edit:
            drag(position("market", "heading") + 10, position("price", "heading") + 10)
            self.assertEqual(tree.order[1:4], ["name", "price", "market"])
            widths = {key: tree.column(key, "width") for key in tree.order}
            separator = position("name", "separator")
            drag(separator, separator + 220)
            widths["name"] += 220
            self.assertEqual(
                {key: tree.column(key, "width") for key in tree.order}, widths
            )
            self.assertLess(tree.xview()[1], 1)
            tree.xview_moveto(1)
            w.root.update()
            self.assertGreater(tree.xview()[0], 0)
            w.refresh()
            self.assertEqual(tree.xview()[1], 1)
            edit.assert_not_called()

        tree._toggle("article")
        columns = [(key, title, tree.base[key]) for key, title in tree.titles.items()]
        restored = Table(
            ttk.Frame(w.root),
            self.store,
            "products",
            columns,
            hidden=("article", "next_check", "seller"),
        )
        self.assertEqual(restored.order, tree.order)
        self.assertEqual(restored.column("name", "width"), widths["name"])
        self.assertIn("article", restored.order)
        restored.reset()
        self.assertEqual(restored.order[:3], ["id", "market", "name"])
        self.assertNotIn("article", restored.order)
        self.assertFalse(restored.widths)

    def test_invalid_table_preferences_do_not_prevent_startup(self):
        tree = self.window.tree
        for value in (
            "invalid",
            "null",
            '{"order":["bad","name"],"widths":{}}',
            '{"order":["name","name"],"widths":{}}',
        ):
            self.store.configure({tree.preference: value})
            tree._restore()
            self.assertEqual(tree.order, tree.defaults)

    def test_product_actions_do_not_stop_other_checks(self):
        w = self.window
        self.store.add(
            [parse_ref("111", "wb"), parse_ref("222", "ozon")], "Краска", "#arton"
        )
        w.toggle()
        first, second = self.store.products()
        self.assertEqual(w.monitor_button.cget("text"), "Остановить")
        self.assertTrue(w.enable_button.instate(["disabled"]))
        w.tree.selection_set(str(first["id"]))
        w.show_details()
        self.assertEqual(w.enable_button.cget("text"), "Отключить товар")
        w.enable_button.invoke()
        self.assertFalse(self.store.product(first["id"])["enabled"])
        self.assertTrue(self.store.product(second["id"])["enabled"])
        self.assertEqual(self.store.setting("monitoring"), "1")
        self.assertTrue(w.check_button.instate(["disabled"]))
        self.assertEqual(w.enable_button.cget("text"), "Включить товар")
        w.enable_button.invoke()
        self.assertTrue(self.store.product(first["id"])["enabled"])
        self.assertTrue(w.check_button.instate(["!disabled"]))
        with patch.object(w, "submit") as submit:
            w.open_card()
            submit.assert_called_once_with("open", first["id"])
        w.monitor_button.invoke()
        self.assertEqual(self.store.setting("monitoring"), "0")
        self.assertTrue(all(p["enabled"] for p in self.store.products()))

    def test_price_per_can_column_tracks_change_of_tag_and_sorts_numerically(self):
        window = self.window
        refs = [parse_ref("111", "wb"), parse_ref("222", "ozon")]
        for pid, ref in enumerate(refs, 1):
            self.store.add([ref], "Краска", "#arton")
            self.store.record(pid, Snapshot(ref, "Краска", pid * 50000), 500)
        window.refresh()
        self.assertEqual(window.tree.set("2", "can_price"), "1 000.00 ₽")
        self.store.edit(2, "Краска", "#6arton", None, "", "", "")
        window.refresh()
        window.sort_products("can_price")
        self.assertEqual(window.tree.get_children(), ("2", "1"))
        self.assertEqual(window.tree.set("2", "can_price"), "166.67 ₽")
        self.assertEqual(window.tree.set("2", "price"), "1 000.00 ₽")
        window.tree.selection_set("2")
        window.show_details()
        self.assertIn("6 шт. · 166.67 ₽ за баллончик", window.details.get())
        self.store.record(2, Snapshot(refs[1], "Краска", None, available=False), 500)
        window.refresh()
        self.assertEqual(window.tree.set("2", "can_price"), "—")

    def test_filters_error_counts_and_numeric_sort_with_unknown_price(self):
        w = self.window
        self.store.add(
            [
                parse_ref("111", "wb"),
                parse_ref("222", "ozon"),
                parse_ref("333", "wb"),
                parse_ref("444", "ozon"),
            ],
            "Краска",
            "#arton",
        )
        with self.store.db() as db:
            db.execute(
                "UPDATE products SET status='Ошибка',issue='Таймаут' WHERE article IN ('111','444')"
            )
            db.execute("UPDATE products SET enabled=0 WHERE article='444'")
            db.execute(
                "UPDATE products SET status='Проверено',price=19000 WHERE article='222'"
            )
            db.execute(
                "UPDATE products SET status='Проверено',price=100000 WHERE article='333'"
            )
        w.refresh()
        self.assertEqual(str(w.metrics["wb"].cget("text")), "1")
        self.assertEqual(str(w.metrics["ozon"].cget("text")), "0")

        def articles():
            return [w.tree.set(iid, "article") for iid in w.tree.get_children()]

        w.sort_products("price")
        self.assertEqual(articles()[:2], ["222", "333"])
        w.sort_products("price")
        w.refresh()
        self.assertEqual(articles()[:2], ["333", "222"])
        w.state_filter.set("С ошибками")
        self.assertEqual(articles(), ["111"])
        w.market.set("Ozon")
        self.assertEqual(articles(), [])
        w.state_filter.set("Ниже порога")
        self.assertEqual(articles(), ["222"])
        w.tag_filter.set("#2arton")
        self.assertEqual(articles(), [])
        w.reset_filters()
        self.assertEqual(len(articles()), 4)
