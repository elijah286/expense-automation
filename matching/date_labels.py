"""Receipt date headings grouped by role. Language selects vocabulary, never numeric date order."""

import re
import unicodedata


# Keep the roles specific. A generic date, a booking date, or a destination
# elsewhere on the page is not evidence of the day a ride took place.
_RIDES = {
    "en": "|".join(f"{role} {field}" for role in ("ride", "trip", "pickup", "pick up", "pick-up", "journey")
                   for field in ("date", "info", "information", "details", "date and time", "date & time")),
    "es": "fecha del viaje|fecha de viaje|fecha del trayecto|fecha de recogida|fecha de recolección|"
          "fecha del traslado|detalles del viaje|datos del viaje|información del viaje|información del trayecto|"
          "detalles del trayecto|detalles de la carrera|fecha de la carrera|fecha y hora de recogida|"
          "detalles de viaje|información de viaje|fecha y hora del viaje|fecha de la recogida",
    "fr": "date du trajet|date de la course|date du voyage|date de prise en charge|date du transfert|"
          "détails du trajet|détails de la course|détails du voyage|informations sur le trajet|"
          "informations sur la course|informations du trajet|date et heure de prise en charge|"
          "informations sur le voyage|informations de course|date de course|détails de la prise en charge",
    "de": "fahrtdatum|fahrtdetails|fahrtdaten|fahrtinformationen|informationen zur fahrt|"
          "details zur fahrt|datum der fahrt|abholdatum|reisedatum|reisedetails",
    "it": "data della corsa|data del viaggio|data di ritiro|data di prelievo|dettagli della corsa|"
          "dettagli del viaggio|informazioni sulla corsa|informazioni sul viaggio",
    "pt": "data da viagem|data da corrida|data do trajeto|data de embarque|data de recolha|data da coleta|"
          "detalhes da viagem|detalhes da corrida|dados da viagem|informações da viagem|informações da corrida",
    "nl": "ritdatum|datum van de rit|ritgegevens|ritdetails|ritinformatie|ophaaldatum|reisdatum|reisgegevens",
    "ca": "data del viatge|data del trajecte|detalls del viatge|detalls del trajecte|data de recollida",
    "pl": "data przejazdu|data podróży|data odbioru|szczegóły przejazdu|szczegóły podróży|informacje o przejeździe",
    "cs": "datum jízdy|datum cesty|datum vyzvednutí|podrobnosti o jízdě|údaje o jízdě",
    "sv": "resedatum|resedetaljer|reseinformation|information om resan|upphämtningsdatum",
    "nb": "reisedato|turdato|turdetaljer|reiseinformasjon|hentedato",
    "da": "rejsedato|oplysninger om turen|afhentningsdato|rejsedetaljer",
    "fi": "matkan päivämäärä|matkapäivä|matkan tiedot|noutopäivä",
    "ro": "data călătoriei|data cursei|detaliile cursei|detalii despre cursă|data preluării",
    "hu": "utazás dátuma|az utazás dátuma|utazás részletei|az utazás részletei|felvétel dátuma",
    "tr": "yolculuk tarihi|yolculuk bilgileri|yolculuk detayları|seyahat tarihi|alış tarihi",
    "el": "ημερομηνία διαδρομής|λεπτομέρειες διαδρομής|στοιχεία διαδρομής|ημερομηνία παραλαβής",
    "ru": "дата поездки|дата подачи|дата и время поездки|детали поездки|информация о поездке|сведения о поездке",
    "uk": "дата поїздки|деталі поїздки|інформація про поїздку|дата подачі",
    "ja": "乗車日|乗車日時|乗車情報|乗車詳細|乗車の詳細|ご乗車日|ご乗車情報|配車日時|お迎え日時|移動の詳細|乗車日付",
    "zh": "行程日期|行程信息|行程資訊|行程详情|行程詳情|乘车日期|乘車日期|乘车时间|乘車時間|"
          "上车日期|上車日期|上车时间|上車時間|用车日期|用車日期|出行日期|搭乘日期",
    "ko": "탑승일|탑승 일자|탑승 날짜|탑승 일시|탑승 정보|이용 날짜|이용 일자|운행 정보|여정 세부 정보|승차 정보|승차일",
    "ar": "تاريخ الرحلة|تاريخ المشوار|تفاصيل الرحلة|تفاصيل المشوار|معلومات الرحلة|تاريخ الاستلام|تاريخ الركوب",
    "he": "תאריך הנסיעה|תאריך נסיעה|פרטי הנסיעה|פרטי נסיעה|תאריך האיסוף",
    "hi": "यात्रा की तारीख|यात्रा की तिथि|यात्रा का विवरण|यात्रा की जानकारी|राइड की तारीख|पिकअप की तारीख",
    "bn": "যাত্রার তারিখ|ভ্রমণের তারিখ|রাইডের বিবরণ|যাত্রার বিবরণ",
    "ta": "பயண தேதி|பயணத் தேதி|பயண விவரங்கள்",
    "th": "วันที่เดินทาง|วันที่โดยสาร|รายละเอียดการเดินทาง|ข้อมูลการเดินทาง|วันที่รับ",
    "vi": "ngày đi|ngày đón|ngày chuyến đi|chi tiết chuyến đi|thông tin chuyến đi",
    "id": "tanggal perjalanan|tanggal penjemputan|detail perjalanan|rincian perjalanan|informasi perjalanan",
    "ms": "tarikh perjalanan|tarikh pengambilan|butiran perjalanan|maklumat perjalanan",
}


def _heading_key(value: str) -> str:
    """Tolerate case and missing Latin accents in OCR without stripping Indic vowel marks."""
    if value.isascii():
        return value.lower()
    value = unicodedata.normalize("NFKC", value).lower().replace("i\u0307", "i").replace("ı", "i")
    return "".join(
        unicodedata.normalize("NFD", char)[0] if "LATIN" in unicodedata.name(char, "") else char
        for char in value
    )


class DateHeadings:
    """Match a full field name while preserving the original date text."""

    def __init__(self, groups: dict[str, str]):
        self.languages = {_heading_key(label): lang for lang, group in groups.items() for label in group.split("|")}
        self.longest = max(map(len, self.languages))
        labels = "|".join(map(re.escape, sorted(self.languages, key=len, reverse=True)))
        self.pattern = re.compile(r"^(?:" + labels + r")(?=$|[\s:/|(\[–—-]|\d)")

    def match(self, row: str) -> tuple[str, str] | None:
        if not row or not row[0].isalpha():
            return None
        match = self.pattern.match(_heading_key(row[:self.longest + 1]))
        if not match:
            return None
        return self.languages[match[0]], row[match.end():].strip()


RIDE = DateHeadings(_RIDES)

# Keep explicit settlement and purchase evidence separate from the bill's
# issue date. A plain "Date" on a receipt is only a suggestion.
PURCHASE = DateHeadings({
    "en": "purchase date|date of purchase|sale date|date of sale|transaction date|transactiondate|date of transaction|"
          "date paid|paid on|payment date|date of payment|receipt date|date of receipt|purchase date and time|"
          "transaction date and time|transaction date/time|payment date/time|sale date/time|purchase date/time",
    "de": "kaufdatum|zahlungsdatum|transaktionsdatum|belegdatum|verkaufsdatum|bezahlt am|datum des kaufs",
    "fr": "date d'achat|date de l'achat|date de paiement|date du paiement|payé le|date de la transaction|"
          "date de transaction|date de vente|date du reçu|date du ticket",
    "es": "fecha de compra|fecha de la compra|fecha de pago|fecha de transacción|fecha del pago|"
          "fecha de la transacción|fecha de operación|fecha de venta|fecha del recibo|pagado el|fecha y hora de compra",
    "it": "data acquisto|data pagamento|data di pagamento|data del pagamento|data di acquisto|data dell'acquisto|"
          "data della transazione|data dello scontrino|data della ricevuta",
    "pt": "data da compra|data de compra|data do pagamento|data de pagamento|data da transação|data do recibo|pago em",
    "nl": "aankoopdatum|betalingsdatum|betaaldatum|transactiedatum|datum van aankoop|datum van betaling|datum van de bon",
    "pl": "data zakupu|data płatności|data transakcji|data sprzedaży|data paragonu",
    "cs": "datum nákupu|datum platby|datum transakce|datum prodeje|datum účtenky",
    "sv": "köpdatum|betalningsdatum|transaktionsdatum|kvittodatum",
    "nb": "kjøpsdato|betalingsdato|transaksjonsdato|kvitteringsdato",
    "da": "købsdato|transaktionsdato|betalingsdato|kvitteringsdato",
    "fi": "ostopäivä|maksupäivä|tapahtumapäivä|kuitin päivämäärä",
    "ru": "дата покупки|дата оплаты|дата платежа|дата операции|дата транзакции|дата чека",
    "uk": "дата покупки|дата оплати|дата платежу|дата операції|дата чека",
    "ja": "購入日|ご購入日|購入日時|取引日|取引日時|決済日|決済日時|支払日|お支払い日|領収日",
    "zh": "交易日期|交易时间|交易時間|消费日期|消費日期|付款日期|支付日期|支付时间|支付時間|"
          "购买日期|購買日期|付款时间|付款時間|收款日期|收据日期|收據日期",
    "ko": "구매일|구매 일자|구매 날짜|결제일|결제 일시|결제일시|거래일자|거래일시|거래일|영수증 날짜",
    "ar": "تاريخ الشراء|تاريخ الدفع|تاريخ السداد|تاريخ المعاملة|تاريخ الإيصال|تاريخ العملية",
    "hi": "खरीद की तारीख|खरीद की तिथि|भुगतान की तारीख|भुगतान की तिथि|लेनदेन की तारीख|रसीद की तारीख",
    "th": "วันที่ซื้อ|วันที่ชำระเงิน|วันที่ทำรายการ|วันที่ออกใบเสร็จ",
    "ca": "data de pagament|data de compra|data de la transacció|data del rebut",
    "ro": "data plății|data tranzacției|data achiziției|data bonului",
    "hu": "fizetés dátuma|a fizetés dátuma|vásárlás dátuma|a vásárlás dátuma|tranzakció dátuma",
    "tr": "ödeme tarihi|işlem tarihi|satın alma tarihi|satış tarihi|fiş tarihi",
    "el": "ημερομηνία πληρωμής|ημερομηνία αγοράς|ημερομηνία συναλλαγής|ημερομηνία απόδειξης",
    "he": "תאריך תשלום|תאריך התשלום|תאריך רכישה|תאריך הרכישה|תאריך העסקה|תאריך הקבלה",
    "bn": "পেমেন্টের তারিখ|ক্রয়ের তারিখ|লেনদেনের তারিখ|রসিদের তারিখ",
    "ta": "கட்டணம் செலுத்திய தேதி|வாங்கிய தேதி|பரிவர்த்தனை தேதி|ரசீது தேதி",
    "vi": "ngày thanh toán|ngày mua hàng|ngày giao dịch|ngày mua",
    "id": "tanggal pembayaran|tanggal transaksi|tanggal pembelian|tanggal struk",
    "ms": "tarikh pembayaran|tarikh transaksi|tarikh pembelian|tarikh resit|tarikh bayaran",
})

INVOICE = DateHeadings({
    "en": "invoice date|date of invoice|bill date|statement date|folio date|date of issue|issue date",
    "de": "rechnungsdatum|ausstellungsdatum", "fr": "date de facture|date de la facture|date de facturation|date d'émission",
    "es": "fecha de factura|fecha de la factura|fecha de facturación|fecha de emisión",
    "it": "data fattura|data della fattura|data di emissione", "pt": "data da fatura|data de emissão|data da nota fiscal",
    "nl": "factuurdatum", "pl": "data faktury|data wystawienia", "cs": "datum vystavení|datum faktury",
    "sv": "fakturadatum", "nb": "fakturadato", "da": "udstedelsesdato", "fi": "laskun päiväys|laskun päivämäärä",
    "ru": "дата счёта|дата счета|дата выставления счета", "uk": "дата рахунку",
    "ja": "請求日|発行日|請求書発行日", "zh": "开票日期|開票日期|发票日期|發票日期|账单日期|帳單日期",
    "ko": "청구일|발행일|청구 날짜", "ar": "تاريخ الفاتورة|تاريخ الإصدار", "hi": "चालान की तारीख|बिल की तारीख",
    "th": "วันที่ออกใบแจ้งหนี้", "ca": "data de factura|data d'emissió", "ro": "data facturii|data emiterii",
    "hu": "számla kelte", "tr": "fatura tarihi", "el": "ημερομηνία τιμολογίου", "he": "תאריך החשבונית",
    "bn": "চালানের তারিখ", "ta": "விலைப்பட்டியல் தேதி", "vi": "ngày lập hóa đơn|ngày hóa đơn",
    "id": "tanggal faktur", "ms": "tarikh invois",
})

GENERIC = DateHeadings({
    "en": "date|date/time|date and time", "de": "datum", "es": "fecha|fecha y hora", "pt": "data",
    "fi": "päivämäärä", "nb": "dato", "hu": "dátum", "tr": "tarih", "el": "ημερομηνία",
    "ru": "дата", "ja": "日付", "zh": "日期", "ko": "날짜", "ar": "التاريخ|تاريخ", "he": "תאריך",
    "hi": "तारीख|तिथि", "bn": "তারিখ", "ta": "தேதி", "th": "วันที่", "vi": "ngày",
    "id": "tanggal", "ms": "tarikh",
})
