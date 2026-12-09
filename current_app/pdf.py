import pdfkit


wkhtmltopdf_path = r"C:/Program Files/wkhtmltopdf/bin/wkhtmltopdf.exe"


config_pdf = pdfkit.configuration(wkhtmltopdf=wkhtmltopdf_path)
pdfkit.from_file('E:/Database-1 - V0.58/current_app/test.html', 'E:/Database-1 - V0.58/current_app/test_local.pdf', configuration=config_pdf)
