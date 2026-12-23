from decimal import Decimal
import re
from django import forms
from .models import Requisition


class DraftForm(forms.ModelForm):
    amount_requested = forms.DecimalField(
        required=False,
        max_digits=12,
        decimal_places=2,
        min_value=Decimal('0.01'),
        label='Amount Requested (GHS)',
    )

    class Meta:
        model = Requisition
        fields = (
            'requester_name',
            'requester_phone',
            'ministry',
            'team',
            'department',
            'group_name',
            'purpose',
            'description',
            'amount_requested',
            'date_funds_needed',
            'preferred_disbursement_method',
            'preferred_disbursement_details',
            'remarks',
        )
        labels = {
            'requester_name': 'Full Name',
            'requester_phone': 'Phone Number',
            'ministry': 'Ministry',
            'team': 'Team',
            'department': 'Department',
            'group_name': 'Group / Fellowship',
            'purpose': 'Purpose of Request',
            'description': 'Detailed Description & Justification',
            'date_funds_needed': 'Date Funds Needed',
            'preferred_disbursement_method': 'Preferred Disbursement Method',
            'preferred_disbursement_details': 'Payment / Account Details',
            'remarks': 'Additional Remarks',
        }
        widgets = {
            'requester_name': forms.TextInput(attrs={'placeholder': 'e.g. Kwame Mensah'}),
            'requester_phone': forms.TextInput(attrs={'placeholder': 'e.g. 0241234567 or +233241234567'}),
            'ministry': forms.TextInput(attrs={'placeholder': 'Optional (e.g. Music Ministry)'}),
            'team': forms.TextInput(attrs={'placeholder': 'Optional'}),
            'department': forms.TextInput(attrs={'placeholder': 'Optional'}),
            'group_name': forms.TextInput(attrs={'placeholder': 'Optional'}),
            'purpose': forms.TextInput(attrs={'placeholder': 'Brief title of what funds are needed for'}),
            'date_funds_needed': forms.DateInput(attrs={'type': 'date'}),
            'description': forms.Textarea(attrs={
                'rows': 4,
                'placeholder': 'Explain what the funds will cover, key items, or breakdown of expenses...',
            }),
            'preferred_disbursement_details': forms.Textarea(attrs={
                'rows': 3,
                'placeholder': 'e.g. MTN MoMo 024-xxx-xxxx (Registered Name) or Bank Account details',
            }),
            'remarks': forms.Textarea(attrs={
                'rows': 2,
                'placeholder': 'Any extra context for the finance review team (optional)',
            }),
        }

    def __init__(self, *args, submitting=False, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['amount_requested'].widget.attrs['placeholder'] = '0.00'
        if submitting:
            for name in ('requester_name', 'requester_phone', 'purpose', 'description', 'amount_requested'):
                self.fields[name].required = True
        for name, field in self.fields.items():
            css = 'form-control'
            if self.is_bound and name in self.errors:
                css += ' is-invalid'
            field.widget.attrs['class'] = css

    def clean_requester_phone(self):
        # Match the existing member service's normalization; do not silently
        # change the canonical phone format used elsewhere in the application.
        phone = self.cleaned_data['requester_phone'].strip()
        if phone and not re.fullmatch(r'\+?[0-9]{7,15}', phone):
            raise forms.ValidationError('Use 7–15 digits, optionally beginning with +.')
        return phone
