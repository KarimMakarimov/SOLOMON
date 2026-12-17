
from document_agent.excel.excel_engine import create_workbook_from_spec

spec = {
    "title": "JARVIS Chart Test",
    "sheets": [
        {
            "name": "Budget",
            "columns": [
                {"header": "Category", "width": 24},
                {"header": "Cost", "width": 18, "type": "currency"},
            ],
            "rows": [
                ["Motors", 500],
                ["Sensors", 300],
                ["Controllers", 700],
            ],
            "charts": [
                {
                    "type": "clustered_column",
                    "title": "Workshop Budget",
                    "categories": {
                        "column": 0,
                        "first_row": 4,
                        "last_row": 6,
                    },
                    "series": [
                        {
                            "name": "Cost",
                            "column": 1,
                            "first_row": 4,
                            "last_row": 6,
                        }
                    ],
                    "position": "D4",
                }
            ],
        }
    ],
}

result = create_workbook_from_spec(
    spec,
    "/tmp/jarvis_chart_test.xlsx",
)

print(result)
