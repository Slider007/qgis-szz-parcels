"""Панель «Реестр участков в СЗЗ» справа от карты: выбор слоёв, вопрос о зонах, подсветка на карте.

Панель (QDockWidget), а не окно: карта при ней доступна — можно выделять и рисовать (пожелание 08.12.2026)."""

import datetime
import os
import uuid

from qgis.core import (
    Qgis,
    QgsCoordinateReferenceSystem,
    QgsCoordinateTransform,
    QgsExpression,
    QgsExpressionContext,
    QgsExpressionContextUtils,
    QgsFeatureRequest,
    QgsFieldProxyModel,
    QgsGeometry,
    QgsProcessingFeatureSourceDefinition,
    QgsProject,
    QgsSettings,
    QgsVectorLayer,
)
from qgis.gui import (
    QgsCollapsibleGroupBox,
    QgsDateEdit,
    QgsFieldComboBox,
    QgsFileWidget,
    QgsMapLayerComboBox,
    QgsProjectionSelectionWidget,
    QgsRubberBand,
)
from qgis.PyQt.QtCore import Qt, QTimer
from qgis.PyQt.QtGui import QColor
from qgis.PyQt.QtWidgets import (
    QButtonGroup,
    QCheckBox,
    QComboBox,
    QDockWidget,
    QDoubleSpinBox,
    QSpinBox,
    QFormLayout,
    QFrame,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QProgressBar,
    QPushButton,
    QRadioButton,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

from . import core

SETTINGS = "szz_parcels/"
TITLE = "Реестр участков в СЗЗ"
OUTPUT_FOLDER = "Карты СЗЗ"
ALL, SELECTED, LIST = 0, 1, 2
INSIDE_COLOR = QColor(214, 39, 40)
NEAR_COLOR = QColor(255, 140, 0)
SEARCH_COLOR = QColor(31, 119, 180)


def _settings_value(key, default, kind):
    try:
        return QgsSettings().value(SETTINGS + key, default, type=kind)
    except TypeError:
        return default


def _layer_filter(*names):
    """Qgis.LayerFilters из имён. «|» в PyQt5 даёт int, а setFilters(int) устарел —
    отсюда обёртка Qgis.LayerFilters."""
    result = Qgis.LayerFilters()
    for name in names:
        result = Qgis.LayerFilters(result | getattr(Qgis.LayerFilter, name))
    return result


class SzzDialog(QDockWidget):
    def __init__(self, iface, run_callback, nspd_callback=None, parent=None, enterprise_callback=None,
                 stop_callback=None):
        super().__init__(TITLE, parent or iface.mainWindow())
        self.iface = iface
        self.run_callback = run_callback
        self.nspd_callback = nspd_callback
        self.enterprise_callback = enterprise_callback
        self.stop_callback = stop_callback
        self.running = False
        self.setObjectName("SzzParcelsDock")  # QGIS запоминает место панели между запусками
        self.setWindowTitle(TITLE)
        self._connected = []  # (слой, сигнал) — отключаются при смене слоя и закрытии
        self._bands = []
        self.error = None
        self.counts = (0, 0, 0)
        self._many_zones = False
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.setInterval(300)
        self._timer.timeout.connect(self.update_preview)
        self._build()
        self._pick_defaults()
        self._layers_changed()
        self._fit()

    # ------------------------------------------------------------ окно

    def _build(self):
        container = QWidget()
        self.setWidget(container)
        outer = QVBoxLayout(container)
        # содержимое — в прокрутке, внизу всегда видны итог, ход расчёта и кнопки
        self.body = QWidget()
        layout = QVBoxLayout(self.body)
        layout.setContentsMargins(0, 0, 0, 0)
        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.scroll.setWidget(self.body)
        outer.addWidget(self.scroll, 1)

        box = QGroupBox("Предприятие и СЗЗ")
        form = QFormLayout(box)
        self.enterprise = QgsMapLayerComboBox()
        self.enterprise.setFilters(_layer_filter("PolygonLayer", "LineLayer"))
        self.enterprise.setAllowEmptyLayer(True)  # не угадана — пусто, а не первый слой списка
        form.addRow("Граница предприятия:", self.enterprise)
        self.enterprise_selected = QCheckBox("только выделенные объекты")
        form.addRow(self.enterprise_selected)  # галочки — на всю ширину: длинные подписи не раздувают панель
        # граница — участок ЕГРН по номеру (пожелание 2026-10-25, как в «поиске по кадастровому номеру»)
        self.enterprise_cad = QLineEdit()
        self.enterprise_cad.setPlaceholderText("23:43:0000000:123, можно несколько через запятую")
        self.cad_button = QPushButton("Найти на НСПД")
        self.cad_button.setToolTip("Загрузить границу участка предприятия с публичной кадастровой "
                                   "карты НСПД и выбрать её границей. Нужен интернет из России.")
        self.cad_button.clicked.connect(self._load_enterprise)
        self.enterprise_cad.textChanged.connect(self.update_nspd_button)
        self.enterprise_cad.returnPressed.connect(self._load_enterprise)  # Enter — сразу искать
        row = QHBoxLayout()
        row.addWidget(self.enterprise_cad, 1)
        row.addWidget(self.cad_button)
        form.addRow("или по номеру:", row)
        self.extract = QgsFileWidget()
        self.extract.setFilter("Выписка ЕГРН (*.xml)")
        self.extract.setToolTip("XML-выписка ЕГРН о земельном участке предприятия: из неё берётся "
                                "адрес — в Word и в XML для ЕГРН (с кодами ФИАС, ОКАТО, ОКТМО)")
        form.addRow("Выписка ЕГРН (XML):", self.extract)
        self.same = QCheckBox("СЗЗ без слоя — от границы предприятия")
        form.addRow(self.same)
        self.szz_width = QDoubleSpinBox()
        self.szz_width.setRange(0, 100000)
        self.szz_width.setDecimals(0)
        self.szz_width.setSingleStep(50)
        self.szz_width.setSuffix(" м")
        self.szz_width.setSpecialValueText("0 — совпадает с границей")
        self.szz_width.setToolTip("Размер СЗЗ во все стороны от границы предприятия; 0 — СЗЗ "
                                  "совпадает с границей, расстояния считаются от неё")
        self.szz_width.setValue(_settings_value("szz_width", 0.0, float))
        self.szz_width_label = QLabel("Размер СЗЗ:")
        form.addRow(self.szz_width_label, self.szz_width)
        self.szz = QgsMapLayerComboBox()
        self.szz.setFilters(_layer_filter("PolygonLayer"))
        # слой СЗЗ не угадывается: без слоя «СЗЗ…» в проекте выбор пустой, а не слой участков
        self.szz.setAllowEmptyLayer(True)
        self.szz_label = QLabel("Слой СЗЗ:")
        form.addRow(self.szz_label, self.szz)
        self.smooth = QCheckBox("сгладить СЗЗ: углы — дугой по размеру от границы")
        self.smooth.setToolTip("Для «квадратной» СЗЗ с прямыми углами: граница строится заново на "
                               "том же расстоянии от предприятия, углы скруглены. СЗЗ с разным "
                               "размером по сторонам не сглаживается.")
        self.smooth.setChecked(_settings_value("smooth", False, bool))
        form.addRow(self.smooth)
        self.szz_points = QSpinBox()
        self.szz_points.setRange(0, 10000)
        self.szz_points.setSpecialValueText("без ограничения")
        self.szz_points.setToolTip("Сколько поворотных точек будет у скруглённой СЗЗ (каталог, XML). "
                                   "Точки дуги ставятся снаружи: СЗЗ нигде не меньше размера.")
        self.szz_points.setValue(_settings_value("szz_points", core.SZZ_POINTS, int))
        self.szz_points_label = QLabel("Точек на контуре:")
        form.addRow(self.szz_points_label, self.szz_points)
        layout.addWidget(box)

        self.zones_box = QGroupBox("В слое СЗЗ несколько зон — какие взять?")
        zones = QVBoxLayout(self.zones_box)
        self.zone_mode = QButtonGroup(self)
        self.zone_all = QRadioButton()
        self.zone_selected = QRadioButton()
        self.zone_list_radio = QRadioButton("отмеченные в списке:")
        for mode, button in ((ALL, self.zone_all), (SELECTED, self.zone_selected),
                             (LIST, self.zone_list_radio)):
            self.zone_mode.addButton(button, mode)
            zones.addWidget(button)
        self.zone_list = QListWidget()
        self.zone_list.setMaximumHeight(110)
        zones.addWidget(self.zone_list)
        layout.addWidget(self.zones_box)

        box = QGroupBox("Земельные участки")
        form = QFormLayout(box)
        self.parcels = QgsMapLayerComboBox()
        self.parcels.setFilters(_layer_filter("PolygonLayer"))
        # без слоя с кадастровым номером — пусто, а не первый попавшийся полигон (СЗЗ, граница)
        self.parcels.setAllowEmptyLayer(True)
        self.nspd_button = QPushButton("Загрузить с НСПД")
        self.nspd_button.setToolTip(
            "Загрузить земельные участки с публичной кадастровой карты НСПД в зоне поиска: "
            "СЗЗ (или граница предприятия) плюс расстояние поиска. Нужен интернет из России.")
        self.nspd_button.clicked.connect(self._load_nspd)
        form.addRow("Слой участков:", self.parcels)
        # своей строкой: рядом со списком кнопка сжимала его, и имени слоя не было видно
        row = QHBoxLayout()
        row.addWidget(self.nspd_button)
        row.addStretch(1)
        form.addRow("", row)
        self.cad_field = QgsFieldComboBox()
        self.category_field = QgsFieldComboBox()
        self.vri_field = QgsFieldComboBox()
        self.address_field = QgsFieldComboBox()
        for combo in (self.category_field, self.vri_field, self.address_field):
            combo.setAllowEmptyFieldName(True)
        self.cad_field.setFilters(QgsFieldProxyModel.Filter.String)
        form.addRow("Кадастровый номер:", self.cad_field)
        form.addRow("Категория земель:", self.category_field)
        form.addRow("ВРИ по документу:", self.vri_field)
        form.addRow("Адрес участка:", self.address_field)
        # территориальные зоны ПЗЗ: столбец в таблицах и отдельная карта (пожелание 2026-10-27)
        self.terr_zones = QgsMapLayerComboBox()
        self.terr_zones.setFilters(_layer_filter("PolygonLayer"))
        self.terr_zones.setAllowEmptyLayer(True)
        self.terr_zones.setToolTip("Слой территориальных зон (ПЗЗ): у участков в таблицах — столбец "
                                   "«Территориальная зона», к карте СЗЗ — карта градостроительного "
                                   "зонирования. С НСПД загружается кнопкой «Загрузить с НСПД».")
        form.addRow("Территориальные зоны:", self.terr_zones)
        self.nspd_terr = QCheckBox("загружать с НСПД и территориальные зоны (ПЗЗ)")
        self.nspd_terr.setChecked(_settings_value("nspd_terr", True, bool))
        self.nspd_terr.toggled.connect(self._remember)
        form.addRow(self.nspd_terr)
        self.distance = QDoubleSpinBox()
        self.distance.setRange(0, 100000)
        self.distance.setDecimals(0)
        self.distance.setSingleStep(10)
        self.distance.setSuffix(" м")
        self.distance.setValue(_settings_value("distance", 100.0, float))
        form.addRow("Искать за границей СЗЗ до:", self.distance)
        self.share = QCheckBox("указывать долю участка в СЗЗ, %")
        self.share.setChecked(_settings_value("share", True, bool))
        form.addRow(self.share)
        self.direction = QCheckBox("указывать направление от предприятия (румб)")
        self.direction.setChecked(_settings_value("direction", True, bool))
        self.direction_from = QComboBox()
        self.direction_from.addItems(["от центра предприятия", "от ближайшей точки границы"])
        self.direction_from.setCurrentIndex(_settings_value("direction_from", 0, int))
        self.direction_from.setEnabled(self.direction.isChecked())
        self.direction.toggled.connect(self.direction_from.setEnabled)
        self.direction.toggled.connect(self._remember)
        self.direction_from.currentIndexChanged.connect(self._remember)
        form.addRow(self.direction)
        form.addRow("Направление считать:", self.direction_from)
        self.normed = QCheckBox("отмечать нормируемые территории (жильё, сады, отдых, школы, больницы)")
        self.normed.setToolTip("По ВРИ по документу, перечень — СанПиН 2.2.1/2.1.1.1200-03, п. 5.1. "
                               "Столбец в таблицах и отдельный слой нормируемых территорий в СЗЗ.")
        self.normed.setChecked(_settings_value("normed", True, bool))
        self.normed.toggled.connect(self._remember)
        form.addRow(self.normed)
        layout.addWidget(box)

        # допуски расхождения границ: свёрнуто, значения запоминаются
        self.advanced = QgsCollapsibleGroupBox("Дополнительно: допуски расхождения границ")
        self.advanced.setCollapsed(True)
        self.advanced.setSaveCollapsedState(False)
        form = QFormLayout(self.advanced)
        hint = QLabel("Заход в СЗЗ меньше этой площади или полосой уже допуска для категории "
                      "земель участка — расхождение границ, а не попадание в СЗЗ.")
        hint.setWordWrap(True)
        form.addRow(hint)
        self.min_area = self._spin(" м²", 0, 1000000, 1, "min_area", core.MIN_OVERLAP_M2)
        form.addRow("Заход меньше:", self.min_area)
        self.depth_spins = {}
        for key, name in core.DEPTH_NAMES.items():
            spin = self._spin(" м", 0, 1000, 2, "depth_" + key, core.DEPTHS[key])
            self.depth_spins[key] = spin
            form.addRow(name[:1].upper() + name[1:] + ":", spin)
        self.coord_crs = QgsProjectionSelectionWidget()
        self.coord_crs.setOptionVisible(QgsProjectionSelectionWidget.CrsOption.CrsNotSet, True)
        self.coord_crs.setNotSetText("МСК субъекта по месту")
        saved = QgsCoordinateReferenceSystem(_settings_value("coord_crs", "", str))
        self.coord_crs.setCrs(saved)
        self.coord_crs.crsChanged.connect(self._remember)
        form.addRow("СК каталога координат:", self.coord_crs)
        self.defaults_button = QPushButton("По умолчанию")
        self.defaults_button.setToolTip("Вернуть допуски по требованиям Росреестра к точности границ")
        self.defaults_button.clicked.connect(self._default_tolerances)
        form.addRow("", self.defaults_button)
        layout.addWidget(self.advanced)

        box = QGroupBox("Результат: два слоя в проекте и файлы")
        form = QFormLayout(box)
        self.object_name = QLineEdit()
        self.object_name.setPlaceholderText("например, ПС 110 кВ Южная")
        form.addRow("Предприятие (для Word):", self.object_name)
        self.xlsx_on, self.xlsx = self._file_row(form, "Excel:", "Excel (*.xlsx)", "xlsx")
        self.docx_on, self.docx = self._file_row(form, "Word:", "Word (*.docx)", "docx")
        self.map_on = QCheckBox("карта PDF (A3) и макет «Карта СЗЗ»")
        self.map_on.setToolTip("Карта с участками, СЗЗ и зоной поиска; подложка — как включена "
                               "в проекте. Макет можно поправить и вывести заново.")
        self.map_on.setChecked(_settings_value("map", True, bool))
        self.map_on.toggled.connect(self._remember)
        form.addRow("Карта:", self.map_on)
        self.coords = QCheckBox("каталог координат границы СЗЗ (таблица 3, точки на карте)")
        self.coords.setToolTip("Координаты точек границы СЗЗ в МСК субъекта. МСК — по месту "
                               "(нужен интернет) или в «Дополнительно».")
        self.coords.setChecked(_settings_value("coords", True, bool))
        self.coords.toggled.connect(self._remember)
        form.addRow("Координаты:", self.coords)
        self.xml_on = QCheckBox("XML о границе СЗЗ для внесения в ЕГРН")
        self.xml_on.setToolTip("Схема Росреестра interact_entry_boundaries_v02: контур СЗЗ в МСК, "
                               "адрес из выписки ЕГРН. Нужен каталог координат.")
        self.xml_on.setChecked(_settings_value("xml", False, bool))
        form.addRow("ЕГРН:", self.xml_on)
        self.authority = QLineEdit(_settings_value("authority", "", str))
        self.authority.setPlaceholderText("Управление Роспотребнадзора по …")
        self.authority_label = QLabel("Решение принял:")
        form.addRow(self.authority_label, self.authority)
        self.start_date = QgsDateEdit()
        self.start_date.setAllowNull(True)
        self.start_date.clear()
        self.start_date_label = QLabel("СЗЗ действует с:")
        form.addRow(self.start_date_label, self.start_date)
        self.xml_on.toggled.connect(self._remember)
        self.xml_on.toggled.connect(self._update_xml)
        self.coords.toggled.connect(self._update_xml)
        self._update_xml()
        layout.addWidget(box)

        layout.addStretch(1)  # группы прижаты кверху: скрытый вопрос о зонах не оставляет пустот

        self.status = QLabel()
        self.status.setWordWrap(True)
        self.status.setTextFormat(Qt.TextFormat.RichText)
        outer.addWidget(self.status)
        self.progress = QProgressBar()
        self.progress.setRange(0, 100)
        self.progress.setVisible(False)
        outer.addWidget(self.progress)

        buttons = QHBoxLayout()
        buttons.addStretch(1)
        self.run_button = QPushButton("Сформировать")
        self.close_button = QPushButton("Закрыть")
        buttons.addWidget(self.run_button)
        buttons.addWidget(self.close_button)
        self.close_button.clicked.connect(self.close)
        self.run_button.clicked.connect(self._run)
        outer.addLayout(buttons)

        self.enterprise.layerChanged.connect(self._layers_changed)
        self.szz.layerChanged.connect(self._layers_changed)
        self.parcels.layerChanged.connect(self._parcels_changed)
        self.same.toggled.connect(self._layers_changed)
        self.szz_width.valueChanged.connect(self._remember)
        self.szz_width.valueChanged.connect(self.schedule)
        self.szz_width.valueChanged.connect(self._update_points)
        self.smooth.toggled.connect(self._remember)
        self.smooth.toggled.connect(self._update_points)
        self.smooth.toggled.connect(self.schedule)
        self.szz_points.valueChanged.connect(self._remember)
        self.szz_points.valueChanged.connect(self.schedule)
        self.enterprise_selected.toggled.connect(self.schedule)
        self.zone_mode.buttonToggled.connect(self._zone_mode_changed)
        self.zone_list.itemChanged.connect(self.schedule)
        self.distance.valueChanged.connect(self.schedule)
        for combo in (self.cad_field, self.category_field, self.vri_field, self.address_field):
            combo.fieldChanged.connect(self.schedule)
        self.share.toggled.connect(self._remember)

    def _file_row(self, form, label, file_filter, suffix):
        on = QCheckBox()
        on.setToolTip("Сохранять таблицы в {}".format(label.rstrip(":")))
        on.setChecked(_settings_value(suffix, True, bool))
        widget = QgsFileWidget()
        widget.setStorageMode(QgsFileWidget.StorageMode.SaveFile)
        widget.setFilter(file_filter)
        widget.setConfirmOverwrite(True)
        row = QHBoxLayout()
        row.addWidget(on)
        row.addWidget(widget, 1)
        form.addRow(label, row)
        on.toggled.connect(widget.setEnabled)
        on.toggled.connect(self._remember)
        widget.setEnabled(on.isChecked())
        widget.setProperty("suffix", suffix)
        return on, widget

    def _pick_defaults(self):
        """Слои прошлого расчёта в этом проекте, иначе — по названиям и полям: участки — с
        кадастровым номером, СЗЗ — «СЗЗ…», граница — «границ…»/«предприят…». Слои результата
        модуля («В границах СЗЗ», «За границей…») не подставляются никуда: у них есть и «границ»
        в названии, и поле cad_num."""
        project = QgsProject.instance()
        saved = {key: project.layerStore().mapLayer(project.readEntry("szz_parcels", key, "")[0])
                 for key in ("enterprise", "parcels", "szz", "terr_zones")}
        layers = [l for l in project.mapLayers().values()
                  if isinstance(l, QgsVectorLayer) and not _is_result(l)]

        def first(test):
            return next((l for l in layers if test(l)), None)

        polygon = Qgis.GeometryType.Polygon
        # участки — лучший по очкам: у выгрузок НСПД поле cad_num есть и у зданий, и у сооружений,
        # и первым по порядку проекта брался слой «Здания» (у пользователя 20.11 — реестр зданий)
        candidates = [l for l in layers if parcel_score(l) > 0]
        best = max(candidates, key=parcel_score) if candidates else None
        self.parcels.setLayer(saved["parcels"] or best)
        self.szz.setLayer(saved["szz"] or first(
            lambda l: l.geometryType() == polygon and any(w in l.name().lower() for w in ("сзз", "санитарно"))))
        enterprise = saved["enterprise"] or first(
            lambda l: l.geometryType() in (polygon, Qgis.GeometryType.Line)
            and any(w in l.name().lower() for w in ("границ", "предприят"))
            and l is not self.parcels.currentLayer())
        self.enterprise.setLayer(enterprise)
        self.terr_zones.setLayer(saved.get("terr_zones") or first(
            lambda l: l.geometryType() == polygon and "территориальн" in l.name().lower()))
        self.same.setChecked(_settings_value("same", False, bool))
        self._parcels_changed()

    def _spin(self, suffix, low, high, decimals, key, default):
        spin = QDoubleSpinBox()
        spin.setRange(low, high)
        spin.setDecimals(decimals)
        spin.setSuffix(suffix)
        spin.setValue(_settings_value(key, default, float))
        spin.setProperty("key", key)
        spin.valueChanged.connect(self._remember)
        spin.valueChanged.connect(self.schedule)
        return spin

    def _default_tolerances(self):
        self.min_area.setValue(core.MIN_OVERLAP_M2)
        for key, spin in self.depth_spins.items():
            spin.setValue(core.DEPTHS[key])

    def tolerances(self):
        """(порог площади, допуски по группам категорий) — как в окне."""
        return self.min_area.value(), {k: s.value() for k, s in self.depth_spins.items()}

    def _remember(self, *args):
        settings = QgsSettings()
        settings.setValue(SETTINGS + "distance", self.distance.value())
        settings.setValue(SETTINGS + "share", self.share.isChecked())
        settings.setValue(SETTINGS + "same", self.same.isChecked())
        if getattr(self, "szz_width", None) is not None:
            settings.setValue(SETTINGS + "szz_width", self.szz_width.value())
            settings.setValue(SETTINGS + "smooth", self.smooth.isChecked())
            settings.setValue(SETTINGS + "szz_points", self.szz_points.value())
        settings.setValue(SETTINGS + "xlsx", self.xlsx_on.isChecked())
        settings.setValue(SETTINGS + "docx", self.docx_on.isChecked())
        if getattr(self, "coord_crs", None) is not None:
            settings.setValue(SETTINGS + "coord_crs", self.coord_crs.crs().authid()
                              if self.coord_crs.crs().isValid() else "")
        if getattr(self, "authority", None) is not None:
            settings.setValue(SETTINGS + "authority", self.authority.text().strip())
        for key in ("direction", "direction_from", "map_on", "coords", "normed", "xml_on", "nspd_terr"):
            widget = getattr(self, key, None)
            if widget is not None:
                value = widget.currentIndex() if key == "direction_from" else widget.isChecked()
                settings.setValue(SETTINGS + {"map_on": "map", "xml_on": "xml"}.get(key, key), value)
        for spin in [getattr(self, "min_area", None)] + list(getattr(self, "depth_spins", {}).values()):
            if spin is not None:
                settings.setValue(SETTINGS + spin.property("key"), spin.value())

    # ------------------------------------------------------------ слои

    def _disconnect_layers(self):
        for layer, signal, slot in self._connected:
            try:
                signal.disconnect(slot)
            except (TypeError, RuntimeError):
                pass
        self._connected = []

    def _watch(self, layer):
        if layer is None:
            return
        layer.selectionChanged.connect(self._selection_changed)
        self._connected.append((layer, layer.selectionChanged, self._selection_changed))

    def _layers_changed(self, *args):
        self._disconnect_layers()
        enterprise = self.enterprise.currentLayer()
        szz = None if self.same.isChecked() else self.szz.currentLayer()
        self._watch(enterprise)
        if szz is not None and szz is not enterprise:
            self._watch(szz)
        self.szz.setEnabled(not self.same.isChecked())
        self.szz_label.setEnabled(not self.same.isChecked())
        self.szz_width.setEnabled(self.same.isChecked())
        self.szz_width_label.setEnabled(self.same.isChecked())
        self.smooth.setEnabled(not self.same.isChecked())
        self._update_points()
        self._fill_zones()
        self._update_selection_labels()
        self.update_nspd_button()
        self._suggest_files()
        self.schedule()

    def _update_xml(self, *args):
        """XML для ЕГРН — только с каталогом координат (контур в МСК)."""
        self.xml_on.setEnabled(self.coords.isChecked())
        on = self.xml_on.isChecked() and self.coords.isChecked()
        for widget in (self.authority, self.authority_label, self.start_date, self.start_date_label):
            widget.setEnabled(on)

    def _update_points(self, *args):
        """Число точек нужно, только когда СЗЗ скругляется: размером от границы или сглаживанием."""
        rounded = (self.szz_width.value() > 0) if self.same.isChecked() else self.smooth.isChecked()
        self.szz_points.setEnabled(rounded)
        self.szz_points_label.setEnabled(rounded)

    def _selection_changed(self, *args):
        self._update_selection_labels()
        self._fit()
        self.schedule()

    def _update_selection_labels(self):
        enterprise = self.enterprise.currentLayer()
        count = enterprise.selectedFeatureCount() if enterprise else 0
        self.enterprise_selected.setText("только выделенные объекты ({})".format(count))
        self.enterprise_selected.setEnabled(count > 0)
        if count == 0:
            self.enterprise_selected.setChecked(False)
        szz = self.szz.currentLayer()
        total = szz.featureCount() if szz else 0
        selected = szz.selectedFeatureCount() if szz else 0
        self.zone_all.setText("все зоны слоя, объединить ({})".format(total))
        self.zone_selected.setText("выделенные на карте ({})".format(selected))
        self.zone_selected.setEnabled(selected > 0)
        if selected == 0 and self.zone_mode.checkedId() == SELECTED:
            self.zone_list_radio.setChecked(True)

    def _zone_label_expression(self, layer):
        field = core.find_field(layer.fields().names(), core.ZONE_NAME_FIELDS)
        if field:
            return QgsExpression.quotedColumnRef(field)
        return layer.displayExpression() or "$id"

    def _fill_zones(self):
        szz = self.szz.currentLayer()
        many = (not self.same.isChecked() and szz is not None and szz.featureCount() > 1)
        self._many_zones = many
        self.zones_box.setVisible(many)
        self.zone_list.blockSignals(True)
        self.zone_list.clear()
        if many:
            own = self._enterprise_area(szz.crs())
            expression = QgsExpression(self._zone_label_expression(szz))
            context = QgsExpressionContext(
                QgsExpressionContextUtils.globalProjectLayerScopes(szz))
            for n, feature in enumerate(szz.getFeatures(), 1):
                context.setFeature(feature)
                label = expression.evaluate(context)
                label = str(label) if label not in (None, "") else "объект {}".format(feature.id())
                item = QListWidgetItem("{}. {}".format(n, label[:150]))
                item.setToolTip(label)
                item.setData(Qt.ItemDataRole.UserRole, feature.id())
                item.setFlags(item.flags() | Qt.ItemFlag.ItemIsUserCheckable)
                # своя зона — та, что накрывает границу предприятия; чужие не отмечаются
                mine = own is not None and feature.hasGeometry() and feature.geometry().intersects(own)
                item.setCheckState(Qt.CheckState.Checked if mine else Qt.CheckState.Unchecked)
                self.zone_list.addItem(item)
            if szz.selectedFeatureCount() > 0:
                self.zone_selected.setChecked(True)
            elif self.zone_mode.checkedId() < 0:
                # не объединять по умолчанию: в слое СЗЗ бывают чужие зоны (у пользователя 21.11 —
                # пять соседних предприятий): в списке отмечается своя, остальные — по желанию
                self.zone_list_radio.setChecked(True)
        self.zone_list.blockSignals(False)
        self.zone_list.setEnabled(self.zone_mode.checkedId() == LIST)
        # вопрос о зонах появился или исчез — окно по содержимому, без пустого места
        self._fit()

    def _enterprise_area(self, crs):
        """Граница предприятия (выделенные или все объекты) одной геометрией в СК crs."""
        layer = self.enterprise.currentLayer()
        if layer is None:
            return None
        features = (layer.getSelectedFeatures() if self.enterprise_selected.isChecked()
                    else layer.getFeatures())
        parts = self._geometries(list(features), layer.crs(), crs)
        return QgsGeometry.unaryUnion(parts) if parts else None

    def _zone_mode_changed(self, *args):
        self.zone_list.setEnabled(self.zone_mode.checkedId() == LIST)
        self.schedule()

    def _parcels_changed(self, *args):
        layer = self.parcels.currentLayer()
        names = layer.fields().names() if layer else []
        for combo, candidates in ((self.cad_field, core.CAD_FIELDS),
                                  (self.category_field, core.CATEGORY_FIELDS),
                                  (self.vri_field, core.VRI_DOC_FIELDS),
                                  (self.address_field, core.ADDRESS_FIELDS)):
            combo.blockSignals(True)
            combo.setLayer(layer)
            combo.setField(core.find_field(names, candidates) or "")
            combo.blockSignals(False)
        self.schedule()

    def _suggest_files(self):
        """Файлы по умолчанию — в подпапке «Карты СЗЗ» рядом с проектом (проект не
        сохранён — в домашней папке). Путь, выбранный вручную, не трогается."""
        folder = os.path.join(QgsProject.instance().homePath() or os.path.expanduser("~"),
                              OUTPUT_FOLDER)
        for widget in (self.xlsx, self.docx):
            current = widget.filePath()
            if current and current != widget.property("default"):
                continue
            path = os.path.join(folder, "Реестр участков в СЗЗ." + widget.property("suffix"))
            widget.setProperty("default", path)
            widget.setFilePath(path)

    def update_nspd_button(self):
        """Загрузка с НСПД нужна граница и СЗЗ (или «совпадает с границей»), слой участков — нет."""
        ready = self.enterprise.currentLayer() is not None and (
            self.same.isChecked() or self.szz.currentLayer() is not None)
        self.nspd_button.setEnabled(ready and self.nspd_callback is not None and not self.running)
        # номер не узнан — кнопка всё равно нажимается и объясняет формат, а не молчит серой
        self.cad_button.setEnabled(self.enterprise_callback is not None and not self.running
                                   and bool(self.enterprise_cad.text().strip()))

    def _new_file(self, name):
        """Свободный путь «<name>.gpkg» в «Карты СЗЗ» рядом с проектом (папка создаётся)."""
        folder = os.path.join(QgsProject.instance().homePath() or os.path.expanduser("~"),
                              OUTPUT_FOLDER)
        os.makedirs(folder, exist_ok=True)
        stem = os.path.join(folder, name)
        number = 1
        while os.path.exists(_numbered(stem + ".gpkg", number)):
            number += 1
        return _numbered(stem + ".gpkg", number)

    def _load_enterprise(self):
        numbers = core.cad_numbers(self.enterprise_cad.text())
        if self.enterprise_callback is None or not self.enterprise_cad.text().strip():
            return
        if not numbers:
            self.status.setText("⚠ <b>Кадастровый номер не распознан. Введите его в виде "
                                "33:20:011703:117 — несколько через запятую.</b>")
            return
        self.enterprise_cad.setText(", ".join(numbers))  # как в ЕГРН: с ведущими нулями
        # «:» в имени файла на Windows нельзя — номер с «_»
        name = "Участок предприятия {}".format(numbers[0].replace(":", "_"))
        self.enterprise_callback({"CAD": ", ".join(numbers), "OUTPUT": self._new_file(name)}, self)

    def nspd_parameters(self):
        """Параметры szzparcels:nspd: та же зона, что у реестра, файл — в «Карты СЗЗ»."""
        params = self.parameters_zone()
        params["DISTANCE"] = self.distance.value()
        params["OUTPUT"] = self._new_file("Участки НСПД {}".format(datetime.date.today().isoformat()))
        if self.nspd_terr.isChecked():
            params["TERR_OUT"] = self._new_file("Территориальные зоны НСПД {}".format(
                datetime.date.today().isoformat()))
        return params

    def _load_nspd(self):
        self.nspd_callback(self.nspd_parameters(), self)

    def _xml_path(self):
        """«interact_entry_boundaries_<guid>.xml» — так Росреестр называет файл; guid тот же в файле."""
        base = self.xlsx.filePath() or self.docx.filePath()
        folder = os.path.dirname(base) if base else os.path.join(
            QgsProject.instance().homePath() or os.path.expanduser("~"), OUTPUT_FOLDER)
        return os.path.join(folder, "interact_entry_boundaries_{}.xml".format(uuid.uuid4()))

    def _map_path(self):
        """«Карта СЗЗ.pdf» — рядом с Excel (или в «Карты СЗЗ»), прежняя не затирается."""
        base = self.xlsx.filePath() or self.docx.filePath()
        folder = os.path.dirname(base) if base else os.path.join(
            QgsProject.instance().homePath() or os.path.expanduser("~"), OUTPUT_FOLDER)
        path = os.path.join(folder, "Карта СЗЗ.pdf")
        number = 1
        while os.path.exists(_numbered(path, number)):
            number += 1
        return _numbered(path, number)

    def _output_files(self):
        """Пути Excel и Word. Файл по умолчанию, который уже есть (прежний реестр), не
        затирается: новый получает номер « 2», « 3»… общий для обоих файлов.
        Путь, выбранный вручную, — как есть: при выборе QGIS уже спросил о замене."""
        chosen = {}
        for key, on, widget in (("XLSX", self.xlsx_on, self.xlsx), ("DOCX", self.docx_on, self.docx)):
            if on.isChecked() and widget.filePath():
                chosen[key] = (widget.filePath(), widget.filePath() == widget.property("default"))
        number = 1
        while any(auto and os.path.exists(_numbered(path, number))
                  for path, auto in chosen.values()):
            number += 1
        return {key: _numbered(path, number) if auto else path
                for key, (path, auto) in chosen.items()}

    def _fit(self):
        """Панель не уже содержимого — подписи галочек не обрезаются; высоту держит QGIS,
        лишнее — прокруткой."""
        bar = self.scroll.verticalScrollBar().sizeHint().width()
        self.scroll.setMinimumWidth(self.body.minimumSizeHint().width() + bar)

    # ------------------------------------------------------------ выбор → расчёт

    def zone_choice(self):
        """(режим, fid отмеченных зон) — для слоя СЗЗ с несколькими зонами."""
        if not self._many_zones:
            return ALL, []
        ids = []
        for i in range(self.zone_list.count()):
            item = self.zone_list.item(i)
            if item.checkState() == Qt.CheckState.Checked:
                ids.append(item.data(Qt.ItemDataRole.UserRole))
        mode = self.zone_mode.checkedId()
        return (ALL if mode < 0 else mode), ids

    def _zone_features(self, layer):
        mode, ids = self.zone_choice()
        if mode == SELECTED:
            return layer.getSelectedFeatures()
        if mode == LIST:
            return layer.getFeatures(QgsFeatureRequest().setFilterFids(ids))
        return layer.getFeatures()

    def check(self):
        """Текст ошибки выбора или None."""
        if self.enterprise.currentLayer() is None:
            return "Выберите слой границы предприятия."
        if self.parcels.currentLayer() is None:
            return "Выберите слой земельных участков или загрузите их кнопкой «Загрузить с НСПД»."
        if not self.cad_field.currentField():
            return "Выберите поле кадастрового номера."
        if not self.same.isChecked():
            if self.szz.currentLayer() is None:
                return "Выберите слой СЗЗ или отметьте «СЗЗ без слоя — от границы предприятия»."
            mode, ids = self.zone_choice()
            if mode == LIST and not ids:
                return "Отметьте в списке хотя бы одну зону."
        return None

    def parameters_zone(self):
        """Граница предприятия и выбранные зоны СЗЗ — общие для реестра и загрузки с НСПД."""
        enterprise = self.enterprise.currentLayer()
        params = {"ENTERPRISE": QgsProcessingFeatureSourceDefinition(
            enterprise.id(), self.enterprise_selected.isChecked())}
        if not self.same.isChecked():
            szz = self.szz.currentLayer()
            mode, ids = self.zone_choice()
            source = QgsProcessingFeatureSourceDefinition(szz.id(), mode == SELECTED)
            if mode == LIST:
                source.filterExpression = "$id IN ({})".format(", ".join(str(i) for i in ids))
            params["SZZ"] = source
            params["SMOOTH"] = self.smooth.isChecked()
        else:
            params["SZZ_WIDTH"] = self.szz_width.value()
        params["SZZ_POINTS"] = self.szz_points.value()
        return params

    def parameters(self):
        """Параметры алгоритма szzparcels:registry по выбору в окне."""
        params = {
            "PARCELS": self.parcels.currentLayer().id(),
            "CAD_FIELD": self.cad_field.currentField(),
            "CATEGORY_FIELD": self.category_field.currentField() or None,
            "VRI_DOC_FIELD": self.vri_field.currentField() or None,
            "ADDRESS_FIELD": self.address_field.currentField() or None,
            "DISTANCE": self.distance.value(),
            "SHARE": self.share.isChecked(),
            "NORMED": self.normed.isChecked(),
            "NORMED_OUT": "TEMPORARY_OUTPUT" if self.normed.isChecked() else None,
            "MIN_OVERLAP": self.min_area.value(),
            "DIRECTION": self.direction.isChecked(),
            "DIRECTION_FROM": self.direction_from.currentIndex(),
            "SEARCH": "TEMPORARY_OUTPUT",
            "SZZ_OUT": "TEMPORARY_OUTPUT",  # сглаженная или заданная размером — слоем для карты
            "MAP_PDF": self._map_path() if self.map_on.isChecked() else None,
            "COORDS": self.coords.isChecked(),
            "COORD_CRS": self.coord_crs.crs() if self.coord_crs.crs().isValid() else None,
            "POINTS": "TEMPORARY_OUTPUT" if self.coords.isChecked() else None,
            "OBJECT": self.object_name.text().strip(),
            "EXTRACT": self.extract.filePath() or None,
            "TERR_ZONES": self.terr_zones.currentLayer().id() if self.terr_zones.currentLayer() else None,
            "ZOUIT_XML": self._xml_path() if self.xml_on.isChecked() and self.coords.isChecked() else None,
            "AUTHORITY": self.authority.text().strip(),
            "START_DATE": (self.start_date.date().toString("yyyy-MM-dd")
                           if not self.start_date.isNull() else ""),
            "INSIDE": "TEMPORARY_OUTPUT",
            "NEAR": "TEMPORARY_OUTPUT",
            "XLSX": None,
            "DOCX": None,
        }
        params.update(self._output_files())
        params.update(self.parameters_zone())
        from .processing.registry_algorithm import SzzRegistryAlgorithm
        for key, spin in self.depth_spins.items():
            params[SzzRegistryAlgorithm.DEPTH_PARAMS[key]] = spin.value()
        return params

    # ------------------------------------------------------------ подсветка

    def schedule(self, *args):
        self._timer.start()

    def _clear_bands(self):
        canvas = self.iface.mapCanvas()
        for band in self._bands:
            band.reset(Qgis.GeometryType.Polygon)
            if canvas.scene() is not None:
                canvas.scene().removeItem(band)
        self._bands = []

    def _band(self, color, fill, width, dashed=False):
        band = QgsRubberBand(self.iface.mapCanvas(), Qgis.GeometryType.Polygon)
        band.setStrokeColor(color)
        fill_color = QColor(color)
        fill_color.setAlpha(fill)
        band.setFillColor(fill_color)
        band.setWidth(width)
        if dashed:
            band.setLineStyle(Qt.PenStyle.DashLine)
        self._bands.append(band)
        return band

    def update_preview(self):
        """Пересчитать выборку и подсветить её на карте."""
        self._clear_bands()
        if not self.isVisible():
            # окно закрыто, а фоновая загрузка с НСПД подставила слой — без окна подсветку
            # не убрать ничем, кроме повторного открытия (у пользователя 27.10 «слои выключены,
            # а границы видны»)
            return
        self.error = self.check()
        if self.error is None:
            try:
                self._preview()
            except ValueError as e:
                self.error = str(e)
        self.run_button.setEnabled(self.running or self.error is None)  # «Остановить» — всегда
        if self.error:
            # без жёсткого цвета: тёмно-красный не читается в тёмной теме QGIS
            self.status.setText("⚠ <b>{}</b>".format(self.error))

    def _geometries(self, features, layer_crs, work_crs):
        transform = None
        if layer_crs != work_crs:
            transform = QgsCoordinateTransform(layer_crs, work_crs, QgsProject.instance())
        result = []
        for feature in features:
            geometry = feature.geometry()
            if geometry is None or geometry.isNull() or geometry.isEmpty():
                continue
            geometry = QgsGeometry(geometry)
            if transform is not None:
                geometry.transform(transform)
            result.append(geometry)
        return result

    def _preview(self):
        enterprise_layer = self.enterprise.currentLayer()
        parcels = self.parcels.currentLayer()
        ent_features = list(enterprise_layer.getSelectedFeatures()
                            if self.enterprise_selected.isChecked()
                            else enterprise_layer.getFeatures())
        wgs = QgsCoordinateReferenceSystem("EPSG:4326")
        rough = self._geometries(ent_features, enterprise_layer.crs(), wgs)
        work_crs = core.working_crs(parcels.crs(), QgsGeometry.unaryUnion(rough) if rough else None)
        try:
            enterprise = core.area_geometry(
                self._geometries(ent_features, enterprise_layer.crs(), work_crs))
        except ValueError:
            raise ValueError("Граница предприятия не замкнута: соедините концы линии в чертеже "
                             "или нарисуйте границу полигоном.")
        if enterprise is None:
            raise ValueError("В границе предприятия нет контуров — выберите другой слой или "
                             "снимите «только выделенные объекты».")
        zone = None
        if not self.same.isChecked():
            szz = self.szz.currentLayer()
            zone = core.area_geometry(
                self._geometries(self._zone_features(szz), szz.crs(), work_crs))
            if zone is None:
                raise ValueError("В выбранных зонах СЗЗ нет контуров — отметьте другую зону "
                                 "или выберите «все зоны слоя».")
            if self.smooth.isChecked():  # как в алгоритме: только «квадратная», охватывающая
                low, high = core.zone_width(enterprise, zone)
                if zone.contains(enterprise) and low > 0 and high - low <= max(0.1 * low, 1.0):
                    zone = core.round_zone(enterprise, round(low, 1), self.szz_points.value())
        elif self.szz_width.value() > 0:  # как в алгоритме: граница + размер СЗЗ
            zone = core.round_zone(enterprise, self.szz_width.value(), self.szz_points.value())
        min_area, depths = self.tolerances()
        classifier = core.Classifier(enterprise, zone, self.distance.value(),
                                     min_overlap=min_area, depths=depths)
        search = classifier.search_area()
        request = core.parcel_request(search, work_crs, parcels.crs(),
                                      QgsProject.instance().transformContext())
        to_work = None
        if parcels.crs() != work_crs:
            to_work = QgsCoordinateTransform(parcels.crs(), work_crs, QgsProject.instance())
        rows, _ = core.collect(parcels.getFeatures(request), self.cad_field.currentField(),
                               to_work, classifier, None, 0,
                               self.category_field.currentField() or None,
                               self.vri_field.currentField() or None)
        inside, near, own = core.split(rows, classifier)
        self.counts = (len(inside), len(near), len(own))

        search_band = self._band(SEARCH_COLOR, 0, 2, dashed=True)
        search_band.setToGeometry(search, work_crs)
        zone_band = self._band(QColor(120, 0, 0), 0, 2)
        zone_band.setToGeometry(classifier.zone, work_crs)
        for items, color in ((inside, INSIDE_COLOR), (near, NEAR_COLOR)):
            geometries = [g for row, _ in items for g in row["geoms"]]
            if geometries:
                band = self._band(color, 90, 1)
                band.setToGeometry(QgsGeometry.collectGeometry(geometries), parcels.crs())
        where = "предприятия" if self.same.isChecked() and not self.szz_width.value() else "СЗЗ"
        self.status.setText(
            "На карте: <b style='color:#d62728'>■</b> в границах СЗЗ — {}, "
            "<b style='color:#ff8c00'>■</b> за границей {} до {:g} м — {}; синий пунктир — "
            "граница поиска. Участков самого предприятия (в таблицы не входят): {}."
            .format(len(inside), where, self.distance.value(), len(near), len(own)))

    # ------------------------------------------------------------ запуск и закрытие

    def _run(self):
        if self.running:
            if self.stop_callback is not None:
                self.stop_callback()
            return
        self.update_preview()
        if self.error:
            return
        self._remember()
        # выбор слоёв — в проект: при следующем открытии окна те же слои, а не угаданные
        project = QgsProject.instance()
        for key, combo in (("enterprise", self.enterprise), ("parcels", self.parcels), ("szz", self.szz),
                           ("terr_zones", self.terr_zones)):
            layer = combo.currentLayer()
            project.writeEntry("szz_parcels", key, layer.id() if layer else "")
        self.run_callback(self.parameters(), self)

    def set_running(self, running, description=""):
        """Идёт фоновая задача: «Сформировать» становится «Остановить», виден ход; загрузки с НСПД
        на это время недоступны."""
        self.running = running
        self.run_button.setText("Остановить" if running else "Сформировать")
        self.progress.setVisible(running)
        self.progress.setValue(0)
        self.progress.setFormat("{} — %p%".format(description) if description else "%p%")
        if running:
            self.run_button.setEnabled(True)
            self.nspd_button.setEnabled(False)
            self.cad_button.setEnabled(False)
        else:
            self.run_button.setEnabled(self.error is None)
            self.update_nspd_button()

    def set_progress(self, value):
        self.progress.setValue(int(value))

    def showEvent(self, event):
        super().showEvent(event)
        self._layers_changed()  # подключить сигналы слоёв и подсветить заново

    def hideEvent(self, event):
        # и «Закрыть», и крестик панели, и вкладка другой панели поверх: подсветка не остаётся на карте
        self.cleanup()
        self._remember()
        super().hideEvent(event)

    def cleanup(self):
        """Для unload(): убрать подсветку и отключить сигналы слоёв."""
        self._timer.stop()
        self._clear_bands()
        self._disconnect_layers()


def _numbered(path, number):
    """«Реестр.xlsx» → «Реестр 2.xlsx»; номер 1 — путь как есть. Без скобок: они ломают
    ссылки на файл (правило пользователя)."""
    if number <= 1:
        return path
    stem, ext = os.path.splitext(path)
    return "{} {}{}".format(stem, number, ext)


# слои с кадастровым номером, но не земельные участки: здания, сооружения, ОКС, зоны, кварталы
NOT_PARCELS = ("здани", "сооруж", "окс", "онс", "квартал", "зоуит", "территориальн", "зоны_и", "сервитут",
               "build", "construct")
PARCEL_WORDS = ("участ", "земельн", "егрн", "кпт", "parcel", "land")


def parcel_score(layer):
    """Насколько слой похож на земельные участки: 0 — не участки."""
    if layer.geometryType() != Qgis.GeometryType.Polygon:
        return 0
    names = layer.fields().names()
    if not core.find_field(names, core.CAD_FIELDS):
        return 0
    name = layer.name().lower()
    if any(w in name for w in NOT_PARCELS):
        return 0
    score = 1
    if core.find_field(names, core.CATEGORY_FIELDS):
        score += 2  # категория земель бывает только у участков
    if any(w in name for w in PARCEL_WORDS):
        score += 2
    if layer.featureCount() > 0:
        score += 1
    return score


RESULT_NAMES = ("в границах сзз", "за границей сзз", "за границей предприятия")


def _is_result(layer):
    """Слой результата этого модуля (метка или название прошлого реестра)."""
    if layer.customProperty("szz_parcels/result", False):
        return True
    return layer.name().lower().startswith(RESULT_NAMES)
