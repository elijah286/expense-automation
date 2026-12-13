"""Printed service-date headings. Language selects vocabulary, never numeric date order."""

import re
import unicodedata


# Keep the roles specific. A generic date, a booking date, or a destination
# elsewhere on the page is not evidence of the day a ride took place.
_HEADINGS = {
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
    value = value.lower().replace("i\u0307", "i").replace("ı", "i")
    return "".join(
        unicodedata.normalize("NFD", char)[0] if "LATIN" in unicodedata.name(char, "") else char
        for char in value
    )


_LANGUAGES = {_heading_key(label): language for language, group in _HEADINGS.items() for label in group.split("|")}
_LONGEST = max(map(len, _LANGUAGES))
_LABEL = re.compile(
    r"^(?:" + "|".join(map(re.escape, sorted(_LANGUAGES, key=len, reverse=True))) + r")(?=$|[\s:/|(\[–—-]|\d)"
)


def ride_heading(row: str) -> tuple[str, str] | None:
    """Return the heading language and the untouched text after it."""
    if not row or not row[0].isalpha():
        return None
    match = _LABEL.match(_heading_key(row[:_LONGEST + 1]))
    if not match:
        return None
    return _LANGUAGES[match[0]], row[match.end():].strip()
