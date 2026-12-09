from flask_wtf import FlaskForm
from flask_wtf.file import FileField, FileAllowed
from wtforms import StringField, SubmitField, FloatField, SelectField, FieldList, SelectMultipleField, BooleanField, IntegerField, DecimalField, DateField, RadioField, TextAreaField, HiddenField, PasswordField
from wtforms.validators import DataRequired, InputRequired, Optional, NumberRange, EqualTo, Length, Regexp, ValidationError

from auth_security import password_strength_errors

ALLOWED_EXTENSIONS = {'png', 'jpg', 'jpeg', 'gif'}


def strong_password(_form, field):
    errors = password_strength_errors(field.data)
    if errors:
        raise ValidationError(errors[0])

def comma_to_dot(value):
    if isinstance(value, str):
        return value.replace(',', '.')
    return value


# List of countries from your provided mapping
COUNTRIES = [
    "","Afghanistan", "Albania", "Algeria", "Andorra", "Angola", "Antigua and Barbuda",
    "Argentina", "Armenia", "Australia", "Austria", "Azerbaijan", "Bahamas", "Bahrain",
    "Bangladesh", "Barbados", "Belarus", "Belgium", "Belize", "Benin", "Bhutan", "Bolivia",
    "Bosnia and Herzegovina", "Botswana", "Brazil", "Brunei", "Bulgaria", "Burkina Faso",
    "Burundi", "Côte d'Ivoire", "Cabo Verde", "Cambodia", "Cameroon", "Canada",
    "Central African Republic", "Chad", "Chile", "China", "Colombia", "Comoros",
    "Congo (Congo-Brazzaville)", "Costa Rica", "Croatia", "Cuba", "Cyprus",
    "Czechia (Czech Republic)", "Democratic Republic of the Congo", "Denmark", "Djibouti",
    "Dominica", "Dominican Republic", "Ecuador", "Egypt", "El Salvador",
    "Equatorial Guinea", "Eritrea", "Estonia", "Eswatini (fmr. \"Swaziland\")", "Ethiopia",
    "Fiji", "Finland", "France", "Gabon", "Gambia", "Georgia", "Germany", "Ghana", "Greece",
    "Grenada", "Guatemala", "Guinea", "Guinea-Bissau", "Guyana", "Haiti", "Holy See",
    "Honduras", "Hungary", "Iceland", "India", "Indonesia", "Iran", "Iraq", "Ireland",
    "Israel", "Italy", "Jamaica", "Japan", "Jordan", "Kazakhstan", "Kenya", "Kiribati",
    "Kuwait", "Kyrgyzstan", "Laos", "Latvia", "Lebanon", "Lesotho", "Liberia", "Libya",
    "Liechtenstein", "Lithuania", "Luxembourg", "Madagascar", "Malawi", "Malaysia",
    "Maldives", "Mali", "Malta", "Marshall Islands", "Mauritania", "Mauritius", "Mexico",
    "Micronesia", "Moldova", "Monaco", "Mongolia", "Montenegro", "Morocco", "Mozambique",
    "Myanmar (formerly Burma)", "Namibia", "Nauru", "Nepal", "Netherlands", "New Zealand",
    "Nicaragua", "Niger", "Nigeria", "North Korea", "North Macedonia", "Norway", "Oman",
    "Pakistan", "Palau", "Palestine State", "Panama", "Papua New Guinea", "Paraguay", "Peru",
    "Philippines", "Poland", "Portugal", "Qatar", "Romania", "Russia", "Rwanda",
    "Saint Kitts and Nevis", "Saint Lucia", "Saint Vincent and the Grenadines", "Samoa",
    "San Marino", "Sao Tome and Principe", "Saudi Arabia", "Senegal", "Serbia",
    "Seychelles", "Sierra Leone", "Singapore", "Slovakia", "Slovenia", "Solomon Islands",
    "Somalia", "South Africa", "South Korea", "South Sudan", "Spain", "Sri Lanka", "Sudan",
    "Suriname", "Sweden", "Switzerland", "Syria", "Taiwan", "Tajikistan", "Tanzania", "Thailand",
    "Timor-Leste", "Togo", "Tonga", "Trinidad and Tobago", "Tunisia", "Turkey", "Turkmenistan",
    "Tuvalu", "Uganda", "Ukraine", "United Arab Emirates", "United Kingdom",
    "United States of America", "Uruguay", "Uzbekistan", "Vanuatu", "Venezuela", "Vietnam",
    "Yemen", "Zambia", "Zimbabwe"
]

CONTINENTS = ["", "ASIA", "AFRIKA", "UK", "EU", "NORTH AMERICA", "SOUTH AMERICA"]
ALL_PLACES = CONTINENTS + COUNTRIES
# Generate choices as list of tuples (value, label)
COUNTRY_CHOICES = [(country, country) for country in COUNTRIES]
ALL_PLACE_CHOICES = [(place, place) for place in ALL_PLACES]

class ChangePasswordForm(FlaskForm):
    current_password = PasswordField('Current password', validators=[DataRequired()])
    new_password = PasswordField(
        'New password',
        validators=[DataRequired(), strong_password]
    )
    confirm_password = PasswordField(
        'Confirm new password',
        validators=[DataRequired(), EqualTo('new_password', message='Passwords must match')]
    )
    submit = SubmitField('Update password')


class CreateUserForm(FlaskForm):
    username = StringField(
        'Username',
        validators=[
            DataRequired(),
            Length(min=3, max=64),
            Regexp(
                r'^[A-Za-z0-9._-]+$',
                message='Use only letters, numbers, dots, hyphens, and underscores.',
            ),
        ],
    )
    role = SelectField(
        'Role',
        choices=[(0, 'User'), (1, 'Admin')],
        coerce=int,
        validators=[InputRequired()],
    )
    password = PasswordField(
        'Temporary password',
        validators=[DataRequired(), strong_password],
    )
    confirm_password = PasswordField(
        'Confirm temporary password',
        validators=[DataRequired(), EqualTo('password', message='Passwords must match')],
    )
    submit = SubmitField('Create user')

class SearchForm(FlaskForm):
    query = StringField('Search', validators=[DataRequired()])
    submit = SubmitField('Search')

class UpdateImporttoysForm(FlaskForm):
    inventory_item_id = HiddenField('Product ID', validators=[DataRequired()])
    Importtoys = IntegerField('Importtoys', validators=[Optional(), NumberRange(min=0)])
    GlobalUSA = IntegerField('GlobalUSA', validators=[Optional(), NumberRange(min=0)])
    Amazon = IntegerField('Amazon', validators=[Optional(), NumberRange(min=0)])
    Zapfilment = IntegerField('Zapfilment', validators=[Optional(), NumberRange(min=0)])
    outbound = IntegerField('outbound', validators=[Optional(), NumberRange(min=0)])
    printed_usa = IntegerField('Printed USA', validators=[Optional(), NumberRange(min=0)])
    submit = SubmitField('Update')

class ToggleCheckmarkForm(FlaskForm):
    submit = SubmitField('Toggle')

# forms.py or within your forms section
class ProductInfoForm(FlaskForm):
    title = StringField('ProductTitle', validators=[DataRequired()])
    asin = StringField('ASIN', validators=[DataRequired()])
    asin_us = StringField('ASIN_US', validators=[Optional()])
    manufacturer = StringField('Manufacturer', validators=[Optional()])
    barcode = StringField('Barcode', validators=[Optional()])
    image = StringField('Primary Image URL', validators=[Optional()])
    image2 = StringField('Image 2 URL', validators=[Optional()])
    image3 = StringField('Image 3 URL', validators=[Optional()])
    image4 = StringField('Image 4 URL', validators=[Optional()])
    image5 = StringField('Image 5 URL', validators=[Optional()])
    image6 = StringField('Image 6 URL', validators=[Optional()])
    image7 = StringField('Image 7 URL', validators=[Optional()])
    model_number = StringField('Model Number', validators=[Optional()])
    country = SelectField('Country', choices=COUNTRY_CHOICES, validators=[Optional()])
    hs_code = StringField('HS Code', validators=[Optional()])
    version_id = StringField('Version ID', validators=[Optional()])
    length       = DecimalField('Length (cm)', places=2,
                        validators=[Optional(), NumberRange(min=0)],
                        filters=[comma_to_dot])
    width        = DecimalField('Width (cm)',  places=2,
                        validators=[Optional(), NumberRange(min=0)],
                        filters=[comma_to_dot])
    height       = DecimalField('Height (cm)', places=2,
                        validators=[Optional(), NumberRange(min=0)],
                        filters=[comma_to_dot])
    weight       = DecimalField('Weight (g)', places=3,
                        validators=[Optional(), NumberRange(min=0)],
                        filters=[comma_to_dot])
    volume = FloatField('Volume', validators=[Optional()])
    amount_carton = FloatField('Amount per Carton', validators=[Optional()])
    carton = SelectField(
        'Carton',
        choices=[
            ('', ''),
            ('Groot', 'Groot'),
            ('Klein', 'Klein'),
            ('Slide', 'Slide'),
            ('LOL', 'LOL'),
            ('USA', 'USA'),
            ('Zwaard Doos', 'Zwaard Doos'),
            ('Eigen Doos', 'Eigen Doos'),
            ('Eigen Doos+Zakje', 'Eigen Doos+Zakje'),
            ('extra klein i.v.m. Gewicht', 'extra klein i.v.m. Gewicht'),
        ],
        default='',
        validators=[Optional()]
    )
    usa_carton = IntegerField('USA Carton Amount', validators=[Optional()])
    weight_carton = FloatField('Carton Weight', validators=[Optional()])
    product_notes = TextAreaField('Product Notes', validators=[Optional()])
    fba_notes = TextAreaField('fba_notes', validators=[Optional()])
    needs_battery = BooleanField('Needs Battery', validators=[Optional()])
    batteries_included = BooleanField('Batteries Included', validators=[Optional()])
    kind_of_battery = SelectField('Kind of Battery', choices=[('AA/AAA', 'AA/AAA'), ('Cell Battery', 'Cell Battery'), ('Other', 'Other')], validators=[Optional()])
    battery_amount = IntegerField('Battery Amount', validators=[Optional()])

    submit = SubmitField('Update Product')

class BulkDeleteForm(FlaskForm):
    selected_products = FieldList(HiddenField('selected_products'))

class InventoryForm(FlaskForm):
    importtoys = IntegerField('Importtoys: ', validators=[Optional()])
    reserved_usa = IntegerField('Reserved USA containers: ', validators=[Optional()])
    globalusa = IntegerField('Global: ', validators=[Optional()])
    amazon = IntegerField('Amazon: ', validators=[Optional()])
    zapfilment = IntegerField("Zapfilment: ", validators=[Optional()])
    outbound = IntegerField("Outbound: ", validators=[Optional()])
    printed_usa = IntegerField("Printed USA: ", validators=[Optional()])
    submit = SubmitField('Update')

class PurchaseForm(FlaskForm):
    supplier_name = StringField('Supplier Name', validators=[DataRequired()])
    date_of_purchase = DateField('Date of Purchase', format='%Y-%m-%d', validators=[DataRequired()])
    completed = BooleanField('Completed')
    submit = SubmitField('Create Purchase')

class PurchaseDetailsForm(FlaskForm):
    product_choice = RadioField('Product Choice', choices=[('existing', 'Existing Product'), ('new', 'New Product')], default='existing')
    product_id = SelectField('Product', coerce=int, validators=[Optional()])
    asin = StringField('ASIN', validators=[Optional()])
    product_title = StringField('Product Title', validators=[Optional()])
    modelnumber = StringField('Modelnumber', validators=[Optional()])
    image = StringField('Image URL', validators=[Optional()])
    purchase_id = SelectField('Purchase', coerce=int, validators=[DataRequired()])
    quantity_ordered = IntegerField('Quantity Ordered', validators=[DataRequired()])
    price_per_unit = StringField('Price Per Unit', validators=[DataRequired()])
    residing_country = SelectField(
        'Location',
        choices=ALL_PLACE_CHOICES,
        validators=[Optional()],
        render_kw={
            'class': 'select2-country',
            'data-placeholder': 'Select a country or Continent',
            'style': 'width:100%'
        }
    )
    currency = SelectField('Currency', choices=[('GBP', 'GBP'), ('EUR', 'EUR'), ('USD', 'USD')])
    price_includes_tax = BooleanField('Price Includes VAT')
    submit = SubmitField('Add Product to Purchase')

    def validate(self, **kwargs):
        if not super(PurchaseDetailsForm, self).validate(**kwargs):
            return False
        if self.product_choice.data == 'existing':
            if not self.product_id.data:
                self.product_id.errors.append('Please select an existing product.')
                return False
        elif self.product_choice.data == 'new':
            pass
        else:
            self.product_choice.errors.append('Invalid product choice.')
            return False
        return True


class ShipmentForm(FlaskForm):
    # purchase_id = SelectField('Purchase', coerce=int)  # Dropdown to select the purchase
    supplier_name = StringField('Supplier')
    shipment_date = DateField('Shipment Date', format='%Y-%m-%d', validators=[DataRequired()])
    submit = SubmitField('Log Shipment')

class ShipmentDetailsForm(FlaskForm):
    shipment_id = SelectField('Packing Slip Number', coerce=int)  # Dropdown to select the shipment
    product_id = SelectField('Product', coerce=int)  # Dropdown to select the product
    quantity_on_packing_slip = IntegerField('Quantity on Packing Slip', validators=[DataRequired()])
    submit = SubmitField('Add Product to Shipment')

class ReceivedProductForm(FlaskForm):
    shipment_id = SelectField('Packing Slip Number', choices=[], coerce=int, validators=[DataRequired()])
    received_product_choice = RadioField(
        'Product Choice',
        choices=[('shipment_details', 'From Shipment Details'), ('other', 'Other')],
        default='shipment_details'
    )
    shipment_detail_id = IntegerField('Product from Shipment', validators=[Optional()])
    product_id = SelectField('Product', choices=[], coerce=int, validators=[Optional()])
    quantity_received = IntegerField('Quantity Received', validators=[DataRequired()])

    # Fields for updating ProductInfo (initially optional)
    manufacturer = StringField('Manufacturer', validators=[Optional()])
    barcode = StringField('Barcode', validators=[Optional()])
    country = SelectField('Country', choices=COUNTRY_CHOICES, validators=[Optional()])
    model_number = StringField('Model Number', validators=[Optional()])
    hs_code = StringField('HS Code', validators=[Optional()])
    length = FloatField('Length', validators=[Optional()])
    width = FloatField('Width', validators=[Optional()])
    height = FloatField('Height', validators=[Optional()])
    weight = FloatField('Weight', validators=[Optional()])
    amount_carton = FloatField('Amount per Carton', validators=[Optional()])
    carton = SelectField(
        'Carton',
        choices=[
            ('', ''),
            ('Groot', 'Groot'),
            ('Klein', 'Klein'),
            ('Slide', 'Slide'),
            ('LOL', 'LOL'),
            ('USA', 'USA'),
            ('Zwaard Doos', 'Zwaard Doos'),
            ('Eigen Doos', 'Eigen Doos'),
            ('Eigen Doos+Zakje', 'Eigen Doos+Zakje'),
            ('extra klein i.v.m. Gewicht', 'extra klein i.v.m. Gewicht'),
        ],
        default='',
        validators=[Optional()]
    )
    usa_carton = IntegerField('USA Carton Amount', validators=[Optional()])
    weight_carton = FloatField('Carton Weight', validators=[Optional()])
    needs_battery = BooleanField('Needs Battery', validators=[Optional()])
    batteries_included = BooleanField('Batteries Included', validators=[Optional()])
    kind_of_battery = SelectField(
        'Kind of Battery',
        choices=[('AA/AAA', 'AA/AAA'), ('Cell Battery', 'Cell Battery'), ('Other', 'Other')],
        validators=[Optional()]
    )
    battery_amount = IntegerField('Battery Amount', validators=[Optional()])
    photo = FileField("Upload Photo", validators=[
        FileAllowed(list(ALLOWED_EXTENSIONS), "Allowed file types are png, jpg, jpeg, gif")
    ])
    product_notes = TextAreaField('Product Notes', validators=[Optional()])
    fba_notes = TextAreaField('fba_notes', validators=[Optional()])

    submit = SubmitField('Log Received Products')

    def validate(self, **kwargs):
        if not super(ReceivedProductForm, self).validate(**kwargs):
            return False

        # Additional validation based on product choice
        if self.received_product_choice.data == 'shipment_details':
            if not self.shipment_detail_id.data:
                self.shipment_detail_id.errors.append('Please select a product from shipment details.')
                return False
        elif self.received_product_choice.data == 'other':
            if not self.product_id.data:
                self.product_id.errors.append('Please select a product.')
                return False
        else:
            self.received_product_choice.errors.append('Invalid product choice.')
            return False

        return True

class EditPurchaseDetailsForm(FlaskForm):
    quantity_ordered = IntegerField('Quantity Ordered', validators=[DataRequired()])
    price_per_unit = DecimalField('Price per Unit', validators=[DataRequired()])
    submit = SubmitField('Update')

# 1. Define the Custom SelectMultipleField
class NoValidationSelectMultipleField(SelectMultipleField):
    """
    Custom SelectMultipleField that bypasses WTForms' choice validation.
    This is useful when choices are loaded dynamically via AJAX.
    """
    def pre_validate(self, form):
        # Override the pre_validate method to skip validation
        pass

# 2. Define the SearchFormVoorraad using the Custom Field
class SearchFormVoorraad(FlaskForm):
    free_text = StringField('Search')
    location = SelectField('Location', choices=[], validators=[Optional()])
    stelling = NoValidationSelectMultipleField('Stelling', choices=[], coerce=int, validators=[Optional()])
    product = SelectMultipleField('Product', choices=[], coerce=int, validators=[Optional()])
    submit = SubmitField('Search')

    def validate(self, **kwargs):
        """
        Custom validation to ensure that at least one of stelling or product is selected.
        """
        if not super(SearchFormVoorraad, self).validate(**kwargs):
            return False
        if not (self.stelling.data or self.product.data):
            self.stelling.errors.append('Please select at least one stelling or product.')
            self.product.errors.append('Please select at least one stelling or product.')
            return False
        return True

class MultiTableExportForm(FlaskForm):
    tables = SelectMultipleField(
        'Select Tables',
        validators=[DataRequired()],
        choices=[]  # Initialize with empty list
    )
    columns = SelectMultipleField(
        'Select Columns',
        validators=[DataRequired()],
        choices=[]  # Initialize with empty list
    )
    submit = SubmitField('Export to CSV')

class ManageProductsForStellingForm(FlaskForm):
    # Products to add to this stelling
    add_products = SelectMultipleField('Add Products', coerce=int, validators=[Optional()])
    # Products to remove from this stelling
    remove_products = SelectMultipleField('Remove Products', coerce=int)

    # New Stickered Picker Field
    stickered = RadioField(
        'Stickered',
        choices=[('0', 'No'), ('1', 'EU'), ('2', 'USA')],
        default='0',
        validators=[DataRequired()],
        description='Whether the association should be stickered.'
    )

    submit_add = SubmitField('Add Selected Products')
    submit_remove = SubmitField('Remove Selected Products')

class ManageStellingenForProductForm(FlaskForm):
    idProductInfo = HiddenField('idProductInfo')
    location = SelectField('Location', choices=[], validators=[DataRequired()])
    add_stellingen = NoValidationSelectMultipleField('Add to Stellingen', coerce=int)
    remove_stellingen = NoValidationSelectMultipleField('Remove from Stellingen', coerce=int, choices=[])

    # New Stickered Picker Field
    stickered = RadioField(
        'Stickered',
        choices=[('0', 'No'), ('1', 'EU'), ('2', 'USA')],
        default='0',
        validators=[DataRequired()],
        description='Whether the association should be stickered.'
    )

    submit_add = SubmitField('Add Selected Stellingen')
    submit_remove = SubmitField('Remove Selected Stellingen')

class ProductDeleteForm(FlaskForm):
    delete_submit = SubmitField('Delete Product')

class EmptyStellingForm(FlaskForm):
    stelling_id = HiddenField('Stelling ID', validators=[DataRequired()])
    submit_empty = SubmitField('Empty Stelling')
