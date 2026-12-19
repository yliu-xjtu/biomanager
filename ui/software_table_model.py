from ui.table_model import RecordTableModel

COLUMNS = ['序号', '软件名称', '登记号', '版本号', '著作权人', '开发完成日期', '权利范围', '标签']
COL_WIDTHS = [68, 250, 140, 70, 150, 120, 120, 160]


class SoftwareTableModel(RecordTableModel):
    columns, widths = COLUMNS, COL_WIDTHS
    fields = ('', 'software_name', 'registration_number', 'version', 'copyright_holder',
              'development_date', 'rights_scope', 'tag_text')

    def get_software_at(self, row):
        return self._data[row] if 0 <= row < len(self._data) else None

    def get_selected_softwares(self, rows):
        return [self._data[r] for r in rows if 0 <= r < len(self._data)]
