from decimal import Decimal
from django.db import transaction
from rest_framework import serializers as drf_serializers

from campusflow_app.models.profile import StudentProfile
from .models import (
    FeeCategory,
    FeeStructure,
    FeeStructureItem,
    StudentFeeInvoice,
    StudentFeeInvoiceItem,
    FeePayment,
)


class FeeCategorySerializer(drf_serializers.ModelSerializer):
    class Meta:
        model = FeeCategory
        fields = "__all__"


class FeeStructureItemSerializer(drf_serializers.ModelSerializer):
    category_name = drf_serializers.CharField(source="category.name", read_only=True)

    class Meta:
        model = FeeStructureItem
        fields = ["id", "category", "category_name", "amount"]


class FeeStructureSerializer(drf_serializers.ModelSerializer):
    items = FeeStructureItemSerializer(many=True, required=False)
    department_name = drf_serializers.CharField(source="department.name", read_only=True)
    program_name = drf_serializers.CharField(source="program.short_name", read_only=True, default=None)
    batch_name = drf_serializers.CharField(source="batch.name", read_only=True, default=None)
    academic_year_ref_name = drf_serializers.CharField(source="academic_year_ref.name", read_only=True, default=None)
    total_amount = drf_serializers.SerializerMethodField()

    class Meta:
        model = FeeStructure
        fields = [
            "id", "name", "department", "department_name",
            "batch_academic_year", "program_enrolled_in",
            "current_semester_year", "items", "total_amount",
            "program", "program_name", "batch", "batch_name",
            "semester_number", "academic_year_ref", "academic_year_ref_name",
            "created_at", "updated_at"
        ]

    def get_total_amount(self, obj):
        return sum(item.amount for item in obj.items.all())

    def validate(self, attrs):
        request = self.context.get("request")
        if request and "items" in request.data:
            items_data = request.data.get("items") or []
            seen_categories = set()
            for item in items_data:
                cat = item.get("category")
                cat_id = cat.get("id") if isinstance(cat, dict) else cat
                if cat_id is not None:
                    if cat_id in seen_categories:
                        cat_obj = FeeCategory.objects.filter(id=cat_id).first()
                        cat_label = f" '{cat_obj.name}' (ID: {cat_id})" if cat_obj else f" (ID: {cat_id})"
                        raise drf_serializers.ValidationError({
                            "items": f"Duplicate fee category{cat_label} detected. Each fee category can only appear once per fee structure. Please combine amounts into a single item or remove duplicates."
                        })
                    seen_categories.add(cat_id)
        return attrs

    @transaction.atomic
    def create(self, validated_data):
        validated_data.pop('items', None)
        items_data = self.context.get('request').data.get('items', []) if self.context.get('request') else []
        structure = FeeStructure.objects.create(**validated_data)

        category_amounts = {}
        for item_data in items_data:
            cat = item_data.get('category')
            cat_id = cat.get('id') if isinstance(cat, dict) else cat
            if cat_id is not None and item_data.get('amount') is not None:
                category_amounts[cat_id] = category_amounts.get(cat_id, Decimal('0.00')) + Decimal(str(item_data['amount']))

        for cat_id, amt in category_amounts.items():
            FeeStructureItem.objects.create(
                fee_structure=structure,
                category_id=cat_id,
                amount=amt
            )
        return structure

    @transaction.atomic
    def update(self, instance, validated_data):
        validated_data.pop('items', None)
        request = self.context.get('request')
        items_data = request.data.get('items', None) if request else None
        instance.name = validated_data.get('name', instance.name)
        instance.department = validated_data.get('department', instance.department)
        instance.batch_academic_year = validated_data.get('batch_academic_year', instance.batch_academic_year)
        instance.program_enrolled_in = validated_data.get('program_enrolled_in', instance.program_enrolled_in)
        instance.current_semester_year = validated_data.get('current_semester_year', instance.current_semester_year)
        instance.program = validated_data.get('program', instance.program)
        instance.batch = validated_data.get('batch', instance.batch)
        instance.semester_number = validated_data.get('semester_number', instance.semester_number)
        instance.academic_year_ref = validated_data.get('academic_year_ref', instance.academic_year_ref)
        instance.save()

        if items_data is not None:
            instance.items.all().delete()
            category_amounts = {}
            for item_data in items_data:
                cat = item_data.get('category')
                cat_id = cat.get('id') if isinstance(cat, dict) else cat
                if cat_id is not None and item_data.get('amount') is not None:
                    category_amounts[cat_id] = category_amounts.get(cat_id, Decimal('0.00')) + Decimal(str(item_data['amount']))

            for cat_id, amt in category_amounts.items():
                FeeStructureItem.objects.create(
                    fee_structure=instance,
                    category_id=cat_id,
                    amount=amt
                )
        return instance


class StudentFeeInvoiceItemSerializer(drf_serializers.ModelSerializer):
    category_name = drf_serializers.CharField(source="category.name", read_only=True)

    class Meta:
        model = StudentFeeInvoiceItem
        fields = ["id", "category", "category_name", "amount"]


class StudentFeeInvoiceSerializer(drf_serializers.ModelSerializer):
    items = StudentFeeInvoiceItemSerializer(many=True, required=False)
    student_name = drf_serializers.SerializerMethodField()
    remaining_balance = drf_serializers.DecimalField(max_digits=12, decimal_places=2, read_only=True)
    fee_structure = drf_serializers.PrimaryKeyRelatedField(
        queryset=FeeStructure.objects.all(),
        required=False,
        allow_null=True,
        default=None
    )

    class Meta:
        model = StudentFeeInvoice
        fields = [
            "id", "student", "student_name", "fee_structure",
            "invoice_number", "due_date", "total_amount",
            "discount_amount", "paid_amount", "remaining_balance",
            "status", "items", "created_at", "updated_at"
        ]
        read_only_fields = ["invoice_number", "paid_amount", "status", "created_at", "updated_at"]

    def get_student_name(self, obj):
        return obj.student.get_full_name() or obj.student.username

    @transaction.atomic
    def create(self, validated_data):
        validated_data.pop('items', None)
        raw_student = self.context.get('request').data.get('student') if self.context.get('request') else None
        if raw_student:
            student_prof = StudentProfile.objects.filter(pk=raw_student).select_related('user').first()
            if student_prof:
                validated_data['student'] = student_prof.user

        items_data = self.context.get('request').data.get('items', []) if self.context.get('request') else []
        invoice = StudentFeeInvoice.objects.create(**validated_data)
        for item_data in items_data:
            cat = item_data.get('category')
            cat_id = cat.get('id') if isinstance(cat, dict) else cat
            amt = item_data.get('amount')
            if cat_id is not None and amt is not None:
                StudentFeeInvoiceItem.objects.create(
                    invoice=invoice,
                    category_id=cat_id,
                    amount=Decimal(str(amt))
                )
        return invoice


class FeePaymentSerializer(drf_serializers.ModelSerializer):
    student_name = drf_serializers.SerializerMethodField()
    invoice_number = drf_serializers.CharField(source="invoice.invoice_number", read_only=True)

    class Meta:
        model = FeePayment
        fields = [
            "id", "invoice", "invoice_number", "amount_paid",
            "payment_method", "transaction_reference",
            "receipt_number", "payment_date", "remarks",
            "collected_by", "student_name"
        ]
        read_only_fields = ["receipt_number", "payment_date", "collected_by"]

    def get_student_name(self, obj):
        return obj.invoice.student.get_full_name() or obj.invoice.student.username
