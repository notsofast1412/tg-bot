"""Real Chromium with intercepted fixtures; no external network or live prices."""

import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock

from playwright.async_api import async_playwright

from paintwatch.browser import BrowserCollector
from paintwatch.bridge import BrowserBridge
from paintwatch.domain import PriceError, Snapshot, parse_ref
from paintwatch.store import Store


@unittest.skipUnless(
    os.getenv("PAINTWATCH_TEST_BROWSER"),
    "Set PAINTWATCH_TEST_BROWSER for Chromium fixture integration",
)
class BrowserSessionTests(unittest.IsolatedAsyncioTestCase):
    async def test_wb_color_price_can_have_nested_payment_labels(self):
        await self.page.set_content(
            '<h1>Краска</h1><div class="price-block"><div><span class="mo-typography_colors_danger">350 ₽</span><span>с <b>WB</b> Кошельком</span></div><div><span>380 ₽</span><span>без <b>WB</b> Кошелька</span></div></div>'
        )
        await self.page.add_script_tag(
            path=str(
                Path(__file__).resolve().parent.parent / "extension" / "extractor.js"
            )
        )
        result = await self.page.evaluate(
            'PaintWatchExtract.visible(document,{market:"wb"})'
        )
        self.assertIsNotNone(result)
        self.assertEqual(result["price"], 35000)

    async def test_hidden_wallet_price_must_not_be_used(self):
        await self.page.set_content(
            '<h1>Краска</h1><div class="price-block"><div style="display:none"><span class="mo-typography_colors_danger">999 ₽</span><span>с WB Кошельком</span></div><div><span>350 ₽</span><span>без WB Кошелька</span></div></div>'
        )
        await self.page.add_script_tag(
            path=str(
                Path(__file__).resolve().parent.parent / "extension" / "extractor.js"
            )
        )
        result = await self.page.evaluate(
            'PaintWatchExtract.visible(document,{market:"wb"})'
        )
        self.assertIsNone(result)

    async def test_extension_visible_price_requires_explicit_payment_label(self):
        await self.page.set_content(
            '<h1>Краска</h1><div data-widget="webPrice"><div><span>655 ₽</span><span>с Ozon Картой</span></div><div>718 ₽ обычная цена</div></div>'
        )
        script = Path(__file__).resolve().parent.parent / "extension" / "extractor.js"
        await self.page.add_script_tag(path=str(script))
        result = await self.page.evaluate(
            'PaintWatchExtract.visible(document,{market:"ozon"})'
        )
        self.assertEqual(result["price"], 65500)
        self.assertEqual(result["price_kind"], "ozon_card")
        await self.page.set_content(
            '<h1>Краска</h1><div data-widget="webPrice">718 ₽ обычная цена</div>'
        )
        await self.page.add_script_tag(path=str(script))
        self.assertIsNone(
            await self.page.evaluate(
                'PaintWatchExtract.visible(document,{market:"ozon"})'
            )
        )
        await self.page.set_content(
            '<h1>Краска</h1><div class="price-block"><div><span class="mo-typography_colors_danger">350 ₽</span> с WB Кошельком</div><div><span>380 ₽</span><span>без WB Кошелька</span></div></div>'
        )
        await self.page.add_script_tag(path=str(script))
        result = await self.page.evaluate(
            'PaintWatchExtract.visible(document,{market:"wb"})'
        )
        self.assertEqual(result["price"], 35000)
        self.assertEqual(result["price_kind"], "wb_wallet")

    async def test_ozon_partner_banks_offer_requires_ozon_bank_in_the_price_row(self):
        folder = Path(__file__).resolve().parent.parent / "extension"
        await self.page.add_script_tag(path=str(folder / "extractor.js"))
        for label, icon, amount, extra, expected in (
            (
                "С банками",
                '<svg width="20" height="20"><title>Ozon Банк</title></svg>',
                "2 683 ₽",
                "",
                268300,
            ),
            (
                "С банками",
                '<img width="20" height="20" alt="Озон Банк">',
                "2 683 ₽",
                "",
                268300,
            ),
            (
                "С банками",
                '<img width="20" height="20" src="/icons/logo-ozon-bank.svg">',
                "2 683 ₽",
                "",
                268300,
            ),
            (
                "С банками",
                '<img width="20" height="20" alt="Другой банк">',
                "2 683 ₽",
                "",
                None,
            ),
            (
                "С банками",
                '<span hidden title="Ozon Банк"></span>',
                "2 683 ₽",
                "",
                None,
            ),
            (
                "С банками",
                "",
                "2 683 ₽",
                "<div><small>С другими банками</small><b>Ozon Банк</b></div>",
                None,
            ),
            (
                "С банками",
                '<span title="Ozon Банк">◉</span>',
                "<s>2 683 ₽</s>",
                "",
                None,
            ),
            ("С банками", '<span title="Ozon Банк">◉</span>', "860 ₽ за 1 л", "", None),
            (
                "С банками",
                '<span title="Ozon Банк">◉</span>',
                "2 683 ₽",
                "<button>2 900 ₽ С банками <b>Ozon Банк</b></button>",
                None,
            ),
        ):
            with self.subTest(label=label, icon=icon, amount=amount, extra=extra):
                markup = (
                    f'<h1>Краска JIGGLE</h1><div data-widget="webPrice"><div><button>'
                    f'<span class="tsHeadline600Large">{amount}</span><span>{label}</span>'
                    f"{icon}</button></div><div>2 981 ₽ <span>С другими банками</span></div>"
                    f"<div>860 ₽ за 1 л</div>{extra}</div><aside>Есть быстрее от 2 766 ₽</aside>"
                )
                report = await self.page.evaluate(
                    """markup => {
                        document.body.innerHTML = markup;
                        return PaintWatchExtract.diagnose(document, {market:'ozon', article:'2677299207', variant:''});
                    }""",
                    markup,
                )
                if expected is None:
                    self.assertIsNone(report["matched"])
                else:
                    self.assertEqual(report["matched"]["price"], expected)
                    self.assertEqual(report["matched"]["price_kind"], "ozon_card")
                self.assertIn("partnerOffers", report["roots"][0])

    async def test_content_observer_reads_dynamic_price_before_page_finishes(self):
        requests = []

        async def route(request_route):
            requests.append(request_route.request.url)
            await request_route.fulfill(
                status=200,
                content_type="text/html",
                body="<html><h1>Краска</h1><div id='root'></div></html>",
            )

        await self.page.route("**/*", route)
        await self.page.goto(
            "https://www.wildberries.ru/catalog/708052242/detail.aspx",
            wait_until="domcontentloaded",
        )
        await self.page.evaluate(
            "window.chrome={runtime:{onMessage:{addListener:fn=>window.collectListener=fn}}}"
        )
        folder = Path(__file__).resolve().parent.parent / "extension"
        await self.page.add_script_tag(path=str(folder / "extractor.js"))
        await self.page.add_script_tag(path=str(folder / "content.js"))
        result = await self.page.evaluate("""async () => {
            const state = await new Promise(resolve => collectListener({type:'paintwatch.ready'}, {}, resolve));
            setTimeout(() => { document.querySelector('#root').innerHTML = '<div><span class="mo-typography_colors_danger">380 ₽</span></div>'; }, 40);
            return new Promise(resolve => collectListener({type:'paintwatch.collect', job:{
                market:'wb',article:'708052242',variant:'',documentId:state.documentId,
                timeout_ms:3000,deadline:Date.now()+3000
            }}, {}, resolve));
        }""")
        self.assertEqual(result["price"], 38000)
        self.assertEqual(result["price_kind"], "wb_wallet")
        self.assertEqual(len(requests), 1)

    async def test_wb_wallet_class_from_user_markup_without_legacy_container(self):
        await self.page.set_content(
            '<h1>Краска</h1><section><span class="mo-typography mo-typography_variant_description '
            'mo-typography_variable-weight_description mo-typography_color_danger priceBlockWalletPrice-E4q0H">261&nbsp;₽</span>'
            "<span>270 ₽</span><del>379 ₽</del></section>"
        )
        await self.page.add_script_tag(
            path=str(
                Path(__file__).resolve().parent.parent / "extension" / "extractor.js"
            )
        )
        result = await self.page.evaluate(
            'PaintWatchExtract.visible(document,{market:"wb"})'
        )
        self.assertEqual(result["price"], 26100)
        self.assertEqual(result["price_kind"], "wb_wallet")
        diagnostic = await self.page.evaluate(
            'PaintWatchExtract.diagnose(document,{market:"wb",article:"708052242",variant:""})'
        )
        self.assertEqual(diagnostic["matched"]["price"], 26100)
        self.assertEqual(diagnostic["walletNodes"][0]["prices"], [26100])
        self.assertEqual(len(diagnostic["roots"]), 1)

    async def test_wb_card_heading_in_button_before_non_card_final_price_from_user_markup(
        self,
    ):
        await self.page.set_content(
            '<h1>Краска</h1><section><button><div><div><h2 class="mo-typography mo-typography_variant_title2 '
            'mo-typography_variable-weight_title2 mo-typography_colors_danger">261&nbsp;₽</h2></div></div></button>'
            '<ins class="mo-typography mo-typography_variant_body mo-typography_variable-weight_body '
            'mo-typography_colors_primary priceBlockFinalPrice--yEKcc">270&nbsp;₽</ins><del>379 ₽</del></section>'
        )
        await self.page.add_script_tag(
            path=str(
                Path(__file__).resolve().parent.parent / "extension" / "extractor.js"
            )
        )
        result = await self.page.evaluate(
            'PaintWatchExtract.visible(document,{market:"wb"})'
        )
        self.assertEqual(result["price"], 26100)
        self.assertEqual(result["price_kind"], "wb_wallet")

    async def test_wb_without_h1_accepts_nested_wallet_price_and_later_updates_name(
        self,
    ):
        ref = parse_ref("708059747", "wb")
        requests = []

        async def route(request_route):
            requests.append(request_route.request.url)
            await request_route.fulfill(
                status=200,
                content_type="text/html; charset=utf-8",
                body=(
                    '<html><body><button class="mo-button priceBlockWalletPrice-dxLZN"><span class="mo-typography '
                    "mo-typography_variant_description mo-typography_variable-weight_description "
                    'mo-typography_colors_danger priceBlockWalletPrice--Eq4oH">261&nbsp;₽</span></button>'
                    '<span class="mo-typography priceBlockFinalPrice--B5CAH">270&nbsp;₽</span></body></html>'
                ),
            )

        await self.page.route("**/*", route)
        await self.page.goto(ref.url, wait_until="domcontentloaded")
        await self.page.evaluate(
            "window.chrome={runtime:{onMessage:{addListener:fn=>window.collectListener=fn}}}"
        )
        folder = Path(__file__).resolve().parent.parent / "extension"
        await self.page.add_script_tag(path=str(folder / "extractor.js"))
        await self.page.add_script_tag(path=str(folder / "content.js"))
        diagnostic = await self.page.evaluate(
            'PaintWatchExtract.diagnose(document,{market:"wb",article:"708059747",variant:""})'
        )
        self.assertFalse(diagnostic["titleFound"])
        self.assertEqual(diagnostic["nameSource"], "article")
        self.assertIsNone(diagnostic["reason"])
        self.assertEqual(diagnostic["matched"]["price"], 26100)
        self.assertEqual(len(diagnostic["walletNodes"]), 1)
        self.store.add([ref], "", "#arton")
        self.store.configure({"monitoring": 1})
        bridge = BrowserBridge(self.store, "fixture")
        for title in (None, "Краска Arton"):
            if title:
                await self.page.evaluate(
                    "document.body.insertAdjacentHTML('afterbegin','<h1>Краска Arton</h1>')"
                )
                self.store.request_scan()
            job = bridge.job()
            result = await self.page.evaluate(
                """job => new Promise(resolve => collectListener({type:'paintwatch.collect',
                job:{...job,deadline:Date.now()+3000}}, {}, resolve))""",
                job,
            )
            bridge.result({**result, "id": job["id"], "lease": job["lease"]})
            p = self.store.product(job["id"])
            self.assertEqual(p["price"], 26100)
            self.assertEqual(p["name"], title or ref.article)
        self.assertEqual(len(self.store.queue()), 1)
        self.assertEqual(len(requests), 1)

    async def test_wb_names_on_pages_with_review_headings_or_missing_h1(self):
        cases = [
            (
                "29220626",
                "664",
                "Баллончик с краской для граффити A305 Classic Red Красный",
                '<h1>4,9</h1><h2 class="productTitle--fixture">{name}</h2>',
            ),
            (
                "112046114",
                "838",
                "Аэрозольная краска для граффити Easy 1000 мл хром",
                '<h1>4,8</h1><script type="application/ld+json">{{"@graph":[{{"@type":"Product","sku":"999","name":"Другой товар"}},{{"@type":"Product","sku":"{article}","name":"{name}"}}]}}</script>',
            ),
            (
                "27415615",
                "531",
                "Краска для граффити в баллончике матовая Черная/BLACK",
                '<h1>4,9</h1><link rel="canonical" href="https://www.wildberries.ru/catalog/{article}/detail.aspx"><meta property="og:title" content="{name}">',
            ),
            (
                "708698210",
                "2592",
                "Аэрозольная краска в баллоне 6 штук набор",
                "<title>{name} {article} купить в интернет-магазине Wildberries</title>",
            ),
        ]
        for article, price, name, template in cases:
            with self.subTest(article=article):
                await self.page.set_content(
                    template.format(name=name, article=article)
                    + f'<span class="mo-typography_colors_danger">{price} ₽</span>'
                )
                await self.page.add_script_tag(
                    path=str(
                        Path(__file__).resolve().parent.parent
                        / "extension"
                        / "extractor.js"
                    )
                )
                report = await self.page.evaluate(
                    "article => PaintWatchExtract.diagnose(document,{market:'wb',article})",
                    article,
                )
                self.assertTrue(report["titleFound"])
                self.assertEqual(report["matched"]["name"], name)
                self.assertEqual(report["matched"]["price"], int(price) * 100)

    async def test_wb_collect_waits_briefly_for_product_title_after_wallet_price(self):
        ref = parse_ref("29220626", "wb")
        await self.page.route(
            "**/*",
            lambda route: route.fulfill(
                content_type="text/html; charset=utf-8",
                body='<h1>4,9</h1><b class="mo-typography_colors_danger">664 ₽</b>',
            ),
        )
        await self.page.goto(ref.url)
        await self.page.evaluate(
            "window.chrome={runtime:{onMessage:{addListener:fn=>window.collectListener=fn}}}"
        )
        for script in ("extractor.js", "content.js"):
            await self.page.add_script_tag(
                path=str(Path(__file__).resolve().parent.parent / "extension" / script)
            )
        result = await self.page.evaluate("""() => new Promise(resolve => {
            collectListener({type:'paintwatch.collect',job:{market:'wb',article:'29220626',variant:'',timeout_ms:2000,deadline:Date.now()+2000}}, {}, resolve);
            setTimeout(() => document.head.insertAdjacentHTML('beforeend','<meta property="og:title" content="Краска Arton">'), 30);
        })""")
        self.assertEqual((result["name"], result["price"]), ("Краска Arton", 66400))

    async def test_wb_accent_price_from_user_markup_reaches_store(self):
        ref = parse_ref("708059747", "wb")
        requests = []

        async def route(request_route):
            requests.append(request_route.request.url)
            await request_route.fulfill(
                status=200,
                content_type="text/html; charset=utf-8",
                body=(
                    '<html><body><h1>Краска</h1><h2 class="mo-typography '
                    "mo-typography_variant_title2 mo-typography_variable-weight_title2 "
                    'mo-typography_variable mo-typography_colors_accent">278&nbsp;₽</h2>'
                    '<span class="mo-typography_colors_primary">300 ₽</span>'
                    "<del>400 ₽</del></body></html>"
                ),
            )

        await self.page.route("**/*", route)
        await self.page.goto(ref.url, wait_until="domcontentloaded")
        await self.page.evaluate(
            "window.chrome={runtime:{onMessage:{addListener:fn=>window.collectListener=fn}}}"
        )
        folder = Path(__file__).resolve().parent.parent / "extension"
        await self.page.add_script_tag(path=str(folder / "extractor.js"))
        await self.page.add_script_tag(path=str(folder / "content.js"))
        diagnostic = await self.page.evaluate(
            'PaintWatchExtract.diagnose(document,{market:"wb",article:"708059747",variant:""})'
        )
        self.assertEqual(len(diagnostic["walletNodes"]), 1)
        self.assertIsNotNone(diagnostic["matched"])
        self.assertEqual(diagnostic["matched"]["price"], 27800)
        self.assertIsNone(diagnostic["reasonCode"])
        self.store.add([ref], "", "#arton")
        self.store.configure({"monitoring": 1})
        bridge = BrowserBridge(self.store, "fixture")
        job = bridge.job()
        result = await self.page.evaluate(
            """job => new Promise(resolve => collectListener({type:'paintwatch.collect',
            job:{...job,deadline:Date.now()+3000}}, {}, resolve))""",
            job,
        )
        self.assertEqual(result["price_kind"], "wb_wallet")
        bridge.result({**result, "id": job["id"], "lease": job["lease"]})
        self.assertEqual(self.store.product(job["id"])["price"], 27800)
        self.assertEqual(len(requests), 1)

    async def test_wb_sold_out_panel_replaces_error_and_ignores_variant_price(self):
        ref = parse_ref("1461941246", "wb")
        html = (
            "<main><h1>Аэрозольная краска для граффити Easy 520мл синяя, 6 штук</h1>"
            '<div role="tooltip"><span class="mo-typography_colors_danger">3 082 ₽</span></div>'
            '<aside id="offer"></aside></main>'
        )
        await self.page.route(
            "**/*",
            lambda route: route.fulfill(
                content_type="text/html; charset=utf-8", body=html
            ),
        )
        await self.page.goto(ref.url)
        await self.page.evaluate(
            "window.chrome={runtime:{onMessage:{addListener:fn=>window.collectListener=fn}}}"
        )
        folder = Path(__file__).resolve().parent.parent / "extension"
        for script in ("extractor.js", "content.js"):
            await self.page.add_script_tag(path=str(folder / script))
        self.store.add([ref], "Краска", "#arton")
        pid = self.store.products()[0]["id"]
        self.store.record(pid, Snapshot(ref, "Краска", 35000), 600)
        self.store.failure(pid, PriceError("Старая ошибка"), 600)
        self.store.request_scan()
        bridge = BrowserBridge(self.store, "fixture")
        job = bridge.job()
        result = await self.page.evaluate(
            """job => {
                setTimeout(() => document.querySelector('#offer').innerHTML =
                    '<div><h2>Нет в наличии</h2></div><div><button>В избранное</button></div><div>GRAFFITIMARKET</div>', 50);
                return new Promise(resolve => collectListener({type:'paintwatch.collect',
                    job:{...job,deadline:Date.now()+3000}}, {}, resolve));
            }""",
            job,
        )
        self.assertEqual(result["evidence"], "wb_sold_out_purchase_panel")
        self.assertNotIn("price", result)
        bridge.result({**result, "id": pid, "lease": job["lease"]})
        product = self.store.product(pid)
        self.assertEqual(product["status"], "Товар закончился")
        self.assertEqual((product["issue"], product["failures"]), ("", 0))
        self.assertIsNone(product["price"])
        self.assertTrue(product["enabled"])
        self.assertGreater(product["next_check"], product["last_success"])
        self.assertEqual(len(self.store.history(pid)), 1)
        self.assertFalse(
            any(event["state"] == "pending" for event in self.store.queue())
        )
        self.assertEqual(bridge.status()["active"], 0)

    async def test_wb_missing_wallet_at_deadline_requests_recheck(self):
        ref = parse_ref("969829335", "wb")
        await self.page.route(
            "**/*",
            lambda route: route.fulfill(
                content_type="text/html; charset=utf-8",
                body="<h1>Краска Belazo</h1>",
            ),
        )
        await self.page.goto(ref.url)
        await self.page.evaluate(
            "window.chrome={runtime:{onMessage:{addListener:fn=>window.collectListener=fn}}}"
        )
        folder = Path(__file__).resolve().parent.parent / "extension"
        for script in ("extractor.js", "content.js"):
            await self.page.add_script_tag(path=str(folder / script))
        self.store.add([ref], "", "#arton")
        pid = self.store.products()[0]["id"]
        self.store.failure(pid, PriceError("Старая ошибка"), 600)
        self.store.request_single_check(pid)
        bridge = BrowserBridge(self.store, "fixture")
        job = bridge.job()
        result = await self.page.evaluate(
            """job => new Promise(resolve => collectListener({type:'paintwatch.collect',
            job:{...job,deadline:Date.now()+500,timeout_ms:500}}, {}, resolve))""",
            job,
        )
        self.assertEqual(result["evidence"], "wb_wallet_price_missing")
        bridge.result({**result, "id": pid, "lease": job["lease"]})
        product = self.store.product(pid)
        self.assertEqual(
            (product["status"], product["price"], product["failures"]),
            ("Цена неизвестна", None, 2),
        )
        self.assertEqual(product["next_check"] - product["last_attempt"], 300)
        self.assertFalse(self.store.queue())

    async def test_wb_sold_out_in_purchase_panel_without_adjacent_favorite(self):
        script = Path(__file__).resolve().parent.parent / "extension" / "extractor.js"
        await self.page.add_script_tag(path=str(script))
        for panel in (
            '<div><h2 class="mo-typography soldOutProduct--CtIDk">Нет в&nbsp;наличии</h2></div>',
            '<section data-testid="buy-box"><h2>Нет в наличии</h2></section>',
            '<section data-testid="buy-box"><h2 aria-label="Нет в наличии">—</h2></section>',
            '<section data-testid="buy-box"><h2>Нет в нали&#8203;чии</h2></section>',
            '<aside class="product-page__order"><button disabled>Нет в наличии</button></aside>',
            "<aside><header><h2>Нет в наличии</h2></header><hr><footer><button>В избранное</button></footer></aside>",
            '<div class="order-block"><h3>Товар временно отсутствует</h3><button>Сообщить о поступлении</button></div>',
        ):
            with self.subTest(panel=panel):
                await self.page.set_content("<main><h1>Краска</h1>" + panel + "</main>")
                result = await self.page.evaluate(
                    "PaintWatchExtract.soldOut(document,{market:'wb',article:'1461941246'})"
                )
                self.assertEqual(
                    result and result["evidence"], "wb_sold_out_purchase_panel"
                )

    async def test_wb_stock_pair_for_displayed_article_without_semantic_controls(self):
        ref = parse_ref("976676068", "wb")
        # Reconstructed from the Belazo screenshot. The supplied source ends inside <head>.
        card = "<main><h1>Аэрозольная краска для граффити фуксия, 2 штуки</h1><dl><dt>Артикул</dt><dd>976676068</dd></dl>"
        panel = "<div><header><span>Нет в наличии</span></header><hr><div><span>В избранное</span></div><footer>ALLCITY</footer></div>"
        await self.page.route(
            "**/*",
            lambda r: r.fulfill(
                content_type="text/html; charset=utf-8", body=card + "</main>"
            ),
        )
        await self.page.goto(ref.url)
        await self.page.evaluate(
            "window.chrome={runtime:{onMessage:{addListener:fn=>window.collectListener=fn}}}"
        )
        folder = Path(__file__).resolve().parent.parent / "extension"
        for script in ("extractor.js", "content.js"):
            await self.page.add_script_tag(path=str(folder / script))
        self.store.add([ref], "Belazo", "#arton")
        pid = self.store.products()[0]["id"]
        self.store.failure(pid, PriceError("Время проверки истекло"), 600)
        self.store.request_single_check(pid)
        bridge = BrowserBridge(self.store, "fixture")
        job = bridge.job()
        result = await self.page.evaluate(
            """([job,panel]) => {
                setTimeout(()=>document.querySelector('main').insertAdjacentHTML('beforeend',panel),50);
                return new Promise(resolve => collectListener({type:'paintwatch.collect',
                    job:{...job,deadline:Date.now()+3000}}, {}, resolve));
            }""",
            [job, panel],
        )
        self.assertEqual(result["evidence"], "wb_sold_out_purchase_panel")
        bridge.result({**result, "id": pid, "lease": job["lease"]})
        product = self.store.product(pid)
        self.assertEqual(
            (product["status"], product["price"], product["failures"]),
            ("Товар закончился", None, 0),
        )
        self.assertFalse(self.store.queue())
        report = await self.page.evaluate(
            "PaintWatchExtract.diagnose(document,PaintWatchExtract.ref(location.href))"
        )
        self.assertTrue(report["wbStock"]["paired"])
        self.assertEqual(report["matched"]["kind"], "sold_out")
        for fragment in (
            card + '<section itemprop="description">' + panel + "</section>",
            card + "<div><span>Нет в наличии</span> <span>В избранное</span></div>",
            card.replace("976676068", "9766760689") + panel,
            card + '<div class="recommendations">' + panel + "</div>",
            card + '<div role="tooltip">' + panel + "</div>",
            card + '<div aria-hidden="true">' + panel + "</div>",
            card + panel + "<button>Добавить в корзину</button>",
            card + panel + '<span class="mo-typography_colors_danger">531 ₽</span>',
            card
            + "<section><h2>Нет в наличии</h2></section><section>В избранное</section>",
        ):
            with self.subTest(fragment=fragment):
                await self.page.evaluate(
                    "html=>document.body.innerHTML=html+'</main>'", fragment
                )
                self.assertIsNone(
                    await self.page.evaluate(
                        "PaintWatchExtract.soldOut(document,PaintWatchExtract.ref(location.href))"
                    )
                )

    async def test_wb_sold_out_requires_current_visible_unavailable_offer(self):
        script = Path(__file__).resolve().parent.parent / "extension" / "extractor.js"
        await self.page.add_script_tag(path=str(script))
        sold = "<h2>Нет в наличии</h2><button>В избранное</button>"
        for fragment in (
            '<div class="order-block"><div class="size-selector"><button disabled>Нет в наличии</button></div></div>',
            '<div class="recommendations"><div class="order-block"><h2>Нет в наличии</h2></div></div>',
            '<div class="order-block"><h2 hidden>Нет в наличии</h2><span>Нет цены</span></div>',
            '<div class="order-block"><h2>Нет в наличии</h2></div><button>Купить сейчас</button>',
            '<div class="recommendations"><h2 class="soldOutProduct--CtIDk">Нет в наличии</h2></div>',
            '<h2 hidden class="soldOutProduct--CtIDk">Нет в наличии</h2>',
            "<aside><h2>Нет в наличии</h2></aside>",
            "<button>В избранное</button>",
            "<p>Нет в наличии</p>",
            f'<div role="tooltip">{sold}</div>',
            f'<section class="recommendations">{sold}</section>',
            f"<aside hidden>{sold}</aside>",
            f'<aside><a href="/catalog/11/detail.aspx">{sold}</a></aside>',
            f"<section><div>{sold}</div><button>Добавить в корзину</button></section>",
            "<div><h2 hidden>Нет в наличии</h2><button>В избранное</button></div>",
        ):
            with self.subTest(fragment=fragment):
                result = await self.page.evaluate(
                    """fragment => {
                        document.body.innerHTML = '<main><h1>Краска</h1>' + fragment + '</main>';
                        return PaintWatchExtract.soldOut(document, {market:'wb', article:'1461941246'});
                    }""",
                    fragment,
                )
                self.assertIsNone(result)

    async def test_ozon_sold_out_search_redirect_reports_no_recommendation_price(self):
        ref = parse_ref("5517253050", "ozon")
        redirect = "https://www.ozon.ru/search/?deny_category_prediction=true&from_global=true&text=paint&product_id=5517253050"
        requests = []

        async def route(request_route):
            requests.append(request_route.request.url)
            if "/product/" in request_route.request.url:
                await request_route.fulfill(
                    status=200,
                    content_type="text/html; charset=utf-8",
                    body=f"<html><body><script>setTimeout(() => location.replace({json.dumps(redirect)}), 20)</script></body></html>",
                )
                return
            await request_route.fulfill(
                status=200,
                content_type="text/html; charset=utf-8",
                body=(
                    "<html><body><aside><div><span>Товар</span> закончился</div>"
                    '<a href="/product/5517253050/">Краска FLAME <s>648 ₽</s></a></aside>'
                    '<main><h1>Похожие предложения</h1><div data-widget="webPrice">'
                    "<span>278 ₽</span><span>с Ozon Картой</span></div>"
                    '<a href="/product/1/">Другая краска 695 ₽</a></main></body></html>'
                ),
            )

        await self.page.route("**/*", route)
        await self.page.goto(ref.url, wait_until="domcontentloaded")
        await self.page.wait_for_url(redirect, wait_until="domcontentloaded")
        self.assertEqual(self.page.url, redirect)
        await self.page.evaluate(
            "window.chrome={runtime:{onMessage:{addListener:fn=>window.collectListener=fn}}}"
        )
        folder = Path(__file__).resolve().parent.parent / "extension"
        await self.page.add_script_tag(path=str(folder / "extractor.js"))
        await self.page.add_script_tag(path=str(folder / "content.js"))
        diagnostic = await self.page.evaluate(
            "PaintWatchExtract.diagnose(document,PaintWatchExtract.ref(location.href))"
        )
        self.assertEqual(diagnostic["matched"]["kind"], "sold_out")
        self.assertIsNone(diagnostic["reasonCode"])
        self.assertNotIn("price", diagnostic["matched"])
        self.store.add([ref], "FLAME", "#arton")
        self.store.record(
            self.store.products()[0]["id"], Snapshot(ref, "FLAME", 64800), 600
        )
        self.store.request_scan()
        bridge = BrowserBridge(self.store, "fixture")
        job = bridge.job()
        result = await self.page.evaluate(
            """job => new Promise(resolve => collectListener({type:'paintwatch.collect',
            job:{...job,deadline:Date.now()+3000}}, {}, resolve))""",
            job,
        )
        self.assertEqual(result["kind"], "sold_out")
        bridge.result({**result, "id": job["id"], "lease": job["lease"]})
        product = self.store.product(job["id"])
        self.assertEqual(product["status"], "Товар закончился")
        self.assertIsNone(product["price"])
        self.assertEqual(product["failures"], 0)
        self.assertEqual(product["issue"], "")
        self.assertEqual(self.store.queue(), [])
        self.assertEqual(len(requests), 2)

    async def test_search_recommendations_and_unrelated_text_do_not_prove_sold_out(
        self,
    ):
        folder = Path(__file__).resolve().parent.parent / "extension"
        current = {
            "market": "ozon",
            "article": "5517253050",
            "variant": "",
            "view": "sold_out_search",
        }
        for notice in (
            "",
            '<div style="display:none">Товар закончился</div>',
            '<a href="/product/1/">Товар закончился</a>',
            '<div><a href="/product/1/">Товар закончился</a></div>',
            "<div><button>Нет в наличии</button></div>",
            "<p>Покупатель написал: товар закончился вчера</p>",
        ):
            with self.subTest(notice=notice):
                await self.page.set_content(
                    '<h1>Поиск</h1><div data-widget="webPrice">278 ₽ с Ozon Картой</div>'
                    + notice
                )
                await self.page.add_script_tag(path=str(folder / "extractor.js"))
                self.assertIsNone(
                    await self.page.evaluate(
                        "current => PaintWatchExtract.soldOut(document,current)",
                        current,
                    )
                )
                self.assertIsNone(
                    await self.page.evaluate(
                        "current => PaintWatchExtract.visible(document,current)",
                        current,
                    )
                )
        await self.page.set_content(
            "<h1>Краска</h1><section><p>Товар закончился</p></section>"
        )
        await self.page.add_script_tag(path=str(folder / "extractor.js"))
        self.assertIsNone(
            await self.page.evaluate(
                'PaintWatchExtract.soldOut(document,{market:"ozon",article:"5517253050"})'
            )
        )

    async def test_sold_out_primary_heading_takes_precedence_over_other_prices(self):
        folder = Path(__file__).resolve().parent.parent / "extension"
        for market in ("wb", "ozon"):
            with self.subTest(market=market):
                await self.page.set_content(
                    '<h1>Товар закончился</h1><span class="mo-typography_colors_accent">278 ₽</span>'
                    '<div data-widget="webPrice">278 ₽ с Ozon Картой</div>'
                )
                await self.page.add_script_tag(path=str(folder / "extractor.js"))
                result = await self.page.evaluate(
                    "market => PaintWatchExtract.diagnose(document,{market,article:'1',variant:''})",
                    market,
                )
                self.assertEqual(result["matched"]["kind"], "sold_out")
                self.assertNotIn("price", result["matched"])
                self.assertIsNone(result["reasonCode"])

    async def test_sold_out_search_spa_transition_is_read_without_fetching_prices(self):
        requests = []

        async def route(request_route):
            requests.append(request_route.request.url)
            await request_route.fulfill(
                status=200,
                content_type="text/html; charset=utf-8",
                body="<html><body><main></main></body></html>",
            )

        await self.page.route("**/*", route)
        await self.page.goto("https://www.ozon.ru/product/5517253050/")
        await self.page.evaluate(
            "window.chrome={runtime:{onMessage:{addListener:fn=>window.collectListener=fn}}}"
        )
        folder = Path(__file__).resolve().parent.parent / "extension"
        await self.page.add_script_tag(path=str(folder / "extractor.js"))
        await self.page.add_script_tag(path=str(folder / "content.js"))
        result = await self.page.evaluate("""() => {
            setTimeout(() => {
                history.replaceState(null,'','/search/?product_id=5517253050');
                document.querySelector('main').innerHTML = '<div>Товар закончился</div><h1>Поиск</h1><div data-widget="webPrice">278 ₽ с Ozon Картой</div>';
            }, 40);
            return new Promise(resolve => collectListener({type:'paintwatch.collect',job:{
                market:'ozon',article:'5517253050',variant:'',timeout_ms:3000,deadline:Date.now()+3000
            }}, {}, resolve));
        }""")
        self.assertEqual(result["kind"], "sold_out")
        self.assertEqual(result["evidence"], "ozon_sold_out_search")
        self.assertIn("/search/?product_id=5517253050", result["url"])
        self.assertEqual(len(requests), 1)

    async def test_wb_missing_title_does_not_make_unconfirmed_price_acceptable(self):
        await self.page.set_content(
            '<div style="color:red">261 ₽</div><span>270 ₽</span>'
        )
        await self.page.add_script_tag(
            path=str(
                Path(__file__).resolve().parent.parent / "extension" / "extractor.js"
            )
        )
        diagnostic = await self.page.evaluate(
            'PaintWatchExtract.diagnose(document,{market:"wb",article:"708059747",variant:""})'
        )
        self.assertIsNone(diagnostic["matched"])
        self.assertFalse(diagnostic["titleFound"])
        self.assertIn("Цена по WB Карте", diagnostic["reason"])

    async def test_wb_card_price_is_stable_across_tags_wrappers_hashes_and_missing_title(
        self,
    ):
        script = str(
            Path(__file__).resolve().parent.parent / "extension" / "extractor.js"
        )
        fixtures = [
            '<span class="mo-typography_colors_danger arbitrary-A">261&nbsp;₽</span><span>270 ₽</span>',
            '<button><h2 class="mo-typography_colors_danger">261 ₽</h2></button><ins>270 ₽</ins>',
            '<button><span><strong class="mo-typography_colors_danger random-B">261 ₽</strong></span></button><span>270 ₽</span>',
            '<div><button><p class="mo-typography_colors_danger">261 ₽</p></button></div><ins>270 ₽</ins>',
            '<span class="mo-typography_color_danger">261 ₽</span><span>270 ₽</span>',
            '<button class="mo-typography_colors_danger"><span class="mo-typography_colors_danger">261 ₽</span></button><span>270 ₽</span>',
            '<h2 class="mo-typography_colors_accent">261&nbsp;₽</h2><ins class="mo-typography_colors_primary">270 ₽</ins>',
            '<span class="mo-typography_colors_danger">261 ₽</span><span class="mo-typography_colors_accent">261 ₽</span><ins>270 ₽</ins>',
        ]
        for card, regular, old in ((261, 270, 379), (444, 664, 869)):
            for n, template in enumerate(fixtures):
                html = template.replace("261", str(card)).replace("270", str(regular))
                for title in ("<h1>Краска</h1>", ""):
                    with self.subTest(n=n, title=bool(title), card=card):
                        await self.page.set_content(
                            title
                            + html
                            + f'<span class="priceBlockOldPrice--WPpN1">{old} ₽</span>'
                        )
                        await self.page.add_script_tag(path=script)
                        result = await self.page.evaluate(
                            '(article) => PaintWatchExtract.visible(document,{market:"wb",article,variant:""})',
                            str(708059747 + n),
                        )
                        self.assertEqual(result["price"], card * 100)
                        self.assertEqual(result["price_kind"], "wb_wallet")
                        self.assertEqual(
                            result["name"], "Краска" if title else str(708059747 + n)
                        )

    async def test_wb_diagnostic_distinguishes_conflicting_card_prices_from_missing_title(
        self,
    ):
        await self.page.set_content(
            '<span class="mo-typography_colors_danger">261 ₽</span><span class="mo-typography_colors_danger">260 ₽</span>'
        )
        await self.page.add_script_tag(
            path=str(
                Path(__file__).resolve().parent.parent / "extension" / "extractor.js"
            )
        )
        result = await self.page.evaluate(
            'PaintWatchExtract.diagnose(document,{market:"wb",article:"708059747",variant:""})'
        )
        self.assertFalse(result["titleFound"])
        self.assertIsNone(result["matched"])
        self.assertEqual(set(result["cardPrices"]), {26100, 26000})
        self.assertEqual(result["reasonCode"], "ambiguous_card_price")

    async def test_wb_does_not_substitute_regular_struck_hidden_or_ambiguous_prices(
        self,
    ):
        script = str(
            Path(__file__).resolve().parent.parent / "extension" / "extractor.js"
        )
        fixtures = [
            "<span>270 ₽</span><del>379 ₽</del>",
            '<span style="color:red">261 ₽</span>',
            '<del class="mo-typography_colors_danger">261 ₽</del>',
            '<span class="mo-typography_colors_danger" style="display:none">261 ₽</span><span>270 ₽</span>',
            '<span class="mo-typography_colors_danger">261 ₽</span><span class="mo-typography_colors_danger">260 ₽</span>',
            '<span class="prefixmo-typography_colors_danger">261 ₽</span>',
            '<span class="mo-typography_colors_danger" style="text-decoration:line-through">869 ₽</span>',
            '<span aria-label="Цена по WB Карте">261 ₽</span>',
            '<span class="mo-typography_colors_danger">261 ₽ 270 ₽</span>',
            '<span class="mo-typography_colors_danger">Скидка 15 ₽</span>',
            '<span class="mo-typography_colors_danger">-15 ₽</span>',
            '<span class="mo-typography_colors_danger">15%</span>',
            '<button style="display:none"><h2 class="mo-typography_colors_danger">261 ₽</h2></button><ins>270 ₽</ins>',
            '<span class="mo-typography_colors_accent" style="display:none">278 ₽</span><span>300 ₽</span>',
            '<del class="mo-typography_colors_accent">278 ₽</del>',
            '<span class="mo-typography_colors_accent" style="text-decoration:line-through">278 ₽</span>',
            '<span class="mo-typography_colors_accent">278 ₽</span><span class="mo-typography_colors_accent">279 ₽</span>',
            '<span class="mo-typography_colors_danger">261 ₽</span><span class="mo-typography_colors_accent">278 ₽</span>',
            '<span class="prefixmo-typography_colors_accent">278 ₽</span>',
            '<span class="mo-typography_colors_accent">Скидка 15 ₽</span>',
            '<span class="mo-typography_colors_accent">-15 ₽</span>',
            '<span class="mo-typography_colors_accent">15%</span>',
            '<span class="mo-typography_colors_accent">278 ₽ 300 ₽</span>',
        ]
        for html in fixtures:
            with self.subTest(html=html):
                await self.page.set_content("<h1>Краска</h1>" + html)
                await self.page.add_script_tag(path=script)
                self.assertIsNone(
                    await self.page.evaluate(
                        'PaintWatchExtract.visible(document,{market:"wb"})'
                    )
                )

    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.store = Store(self.temp.name)
        self.pw = await async_playwright().start()
        # This container-only fixture browser never contacts external hosts.
        # Production uses headed Chromium with chromium_sandbox=True.
        self.browser = await self.pw.chromium.launch(
            executable_path=os.environ["PAINTWATCH_TEST_BROWSER"], headless=True
        )
        self.page = await self.browser.new_page()
        self.collector = BrowserCollector(Path(self.temp.name), self.store)
        self.collector._page = AsyncMock(return_value=self.page)

    async def asyncTearDown(self):
        await self.browser.close()
        await self.pw.stop()
        self.temp.cleanup()

    async def test_price_can_be_read_when_gallery_images_and_media_are_unavailable(
        self,
    ):
        blocked = []

        async def route(request_route):
            if request_route.request.resource_type in ("image", "media"):
                blocked.append(request_route.request.resource_type)
                await request_route.abort()
                return
            await request_route.fulfill(
                status=200,
                content_type="text/html; charset=utf-8",
                body=(
                    '<html><h1>Краска</h1><img src="/gallery.jpg">'
                    '<div data-widget="webPrice"><span>278 ₽</span><span>с Ozon Картой</span></div></html>'
                ),
            )

        await self.page.route("**/*", route)
        await self.page.goto(
            "https://www.ozon.ru/product/196525150/", wait_until="load"
        )
        folder = Path(__file__).resolve().parent.parent / "extension"
        await self.page.add_script_tag(path=str(folder / "extractor.js"))
        result = await self.page.evaluate(
            "PaintWatchExtract.visible(document,PaintWatchExtract.ref(location.href))"
        )
        self.assertEqual(result["price"], 27800)
        self.assertEqual(blocked, ["image"])

    async def test_ozon_same_browser_session_and_card_price(self):
        requests = []

        async def route(request_route):
            request = request_route.request
            requests.append(request.url)
            if "/api/composer-api.bx/" in request.url:
                self.assertEqual(
                    await self.page.evaluate('localStorage.getItem("fixture-session")'),
                    "verified",
                )
                data = {
                    "widgetStates": {
                        "webStickyProducts-1": json.dumps(
                            {"sku": "196525150", "name": "Краска"}
                        ),
                        "webPrice-1": json.dumps(
                            {"cardPrice": "655 ₽", "price": "718 ₽"}
                        ),
                    }
                }
                await request_route.fulfill(
                    status=200, content_type="application/json", body=json.dumps(data)
                )
            else:
                await request_route.fulfill(
                    status=200,
                    content_type="text/html",
                    body='<html><script>localStorage.setItem("fixture-session","verified")</script><body>Product</body></html>',
                )

        await self.page.route("**/*", route)
        self.store.add([parse_ref("196525150", "ozon")], "", "#arton")
        result = await self.collector.fetch(self.store.products()[0])
        self.assertEqual(result.price, 65500)
        self.assertEqual(len(requests), 2)

    async def test_wb_uses_page_response_without_additional_api_request(self):
        api_calls = []

        async def route(request_route):
            if "/cards/v4/detail" in request_route.request.url:
                api_calls.append(request_route.request.url)
                data = {
                    "products": [
                        {
                            "id": 29220564,
                            "name": "Краска",
                            "sizes": [
                                {
                                    "optionId": 1,
                                    "price": {"product": 35000},
                                    "stocks": [{"qty": 2}],
                                }
                            ],
                        }
                    ]
                }
                await request_route.fulfill(
                    status=200, content_type="application/json", body=json.dumps(data)
                )
            else:
                await request_route.fulfill(
                    status=200,
                    content_type="text/html",
                    body='<html><script>fetch("/__internal/u-card/cards/v4/detail?nm=29220564")</script><body>Product</body></html>',
                )

        await self.page.route("**/*", route)
        self.store.add([parse_ref("29220564", "wb")], "", "#arton")
        result = await self.collector.fetch(self.store.products()[0])
        self.assertEqual(result.price, 35000)
        self.assertEqual(len(api_calls), 1)

    async def test_challenge_stops_before_api_and_keeps_page_open(self):
        requests = []

        async def route(request_route):
            requests.append(request_route.request.url)
            await request_route.fulfill(
                status=200,
                content_type="text/html; charset=utf-8",
                body="<html><title>Проверка браузера</title><body>Challenge</body></html>",
            )

        await self.page.route("**/*", route)
        self.store.add([parse_ref("196525150", "ozon")], "", "#arton")
        with self.assertRaises(PriceError) as error:
            await self.collector.fetch(self.store.products()[0])
        self.assertEqual(error.exception.code, "access")
        self.assertEqual(len(requests), 1)
        self.assertFalse(self.page.is_closed())

    async def test_wb_api_rejection_does_not_trigger_another_request(self):
        api_calls = []

        async def route(request_route):
            if "/cards/v4/detail" in request_route.request.url:
                api_calls.append(request_route.request.url)
                await request_route.fulfill(
                    status=429, headers={"retry-after": "1200"}, body=""
                )
            else:
                await request_route.fulfill(
                    status=200,
                    content_type="text/html",
                    body='<html><script>fetch("/__internal/u-card/cards/v4/detail?nm=29220564")</script></html>',
                )

        await self.page.route("**/*", route)
        self.store.add([parse_ref("29220564", "wb")], "", "#arton")
        with self.assertRaises(PriceError) as error:
            await self.collector.fetch(self.store.products()[0])
        self.assertEqual(error.exception.code, "rate_limit")
        self.assertEqual(error.exception.retry_after, 1200)
        self.assertEqual(len(api_calls), 1)
