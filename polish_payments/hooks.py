app_name = "polish_payments"
app_title = "Polish Payments"
app_publisher = "Karol Parzonka"
app_description = "Finds out which Sales Orders have been paid, from the Polish payment processors and bank statements, and books their Payment Entries"
app_email = "me@pondi.dev"
app_license = "gpl-3.0"

# The Sales Orders are woocommerce_conduit's, and so is how the shop is read
required_apps = ["erpnext", "woocommerce_conduit"]

# The Modes of Payment, the processors' clearing accounts, the settings' defaults and Selling Settings'
# proformas, made when missing
after_install = "polish_payments.install.after_install"
after_migrate = "polish_payments.install.after_migrate"

export_python_type_annotations = True
