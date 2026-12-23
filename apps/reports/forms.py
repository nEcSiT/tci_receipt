from django import forms
from apps.contributions.models import ContributionType, EntryMethod, PaymentMode


class PaymentSummaryFilters(forms.Form):
    date_from = forms.DateField(
        required=False,
        label="Date from",
        widget=forms.DateInput(attrs={"type": "date"}),
    )
    date_to = forms.DateField(
        required=False,
        label="Date to",
        widget=forms.DateInput(attrs={"type": "date"}),
    )
    contribution_type = forms.ModelChoiceField(
        queryset=ContributionType.objects.all(),
        required=False,
        label="Contribution type",
        empty_label="All contribution types",
    )
    entry_method = forms.ChoiceField(
        choices=[("", "All entry methods"), *EntryMethod.choices],
        required=False,
        label="Entry method",
    )
    mode = forms.ChoiceField(
        choices=[("", "All payment methods"), *PaymentMode.choices],
        required=False,
        label="Payment method",
    )
    currency = forms.RegexField(
        regex=r"^[A-Z]{3}$",
        max_length=3,
        required=False,
        label="Currency",
        help_text="3-letter code, e.g. GHS",
        widget=forms.TextInput(attrs={"placeholder": "e.g. GHS", "style": "text-transform: uppercase;"}),
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for name, field in self.fields.items():
            css = "form-control"
            if self.is_bound and name in self.errors:
                css += " is-invalid"
            field.widget.attrs["class"] = css

    def clean(self):
        data = super().clean()
        if data.get("date_from") and data.get("date_to") and data["date_from"] > data["date_to"]:
            raise forms.ValidationError("Start date must be on or before end date.")
        return data
