from ui.table_model import RecordTableModel

COLUMNS = ['序号', '专利名称', '专利类型', '专利号', '发明人', '申请日期', '授权日期', '权利人']
COL_WIDTHS = [68, 250, 50, 180, 200, 90, 90, 150]


class PatentTableModel(RecordTableModel):
    columns, widths = COLUMNS, COL_WIDTHS
    fields = ('', 'title', 'patent_type', 'patent_number', 'inventors', 'application_date',
              'grant_date', 'patentee')

    def get_patent_at(self, row):
        return self._data[row] if 0 <= row < len(self._data) else None

    def get_selected_patents(self, rows):
        return [self._data[r] for r in rows if 0 <= r < len(self._data)]
