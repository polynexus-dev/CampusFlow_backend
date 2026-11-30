from datetime import timedelta
from decimal import Decimal
from django.utils import timezone
from rest_framework import serializers as drf_serializers

from .models import BusRoute, BusStopFare, BusSubscription, BusAttendance, BusLocation, BusTrail


class BusStopFareSerializer(drf_serializers.ModelSerializer):
    route_name = drf_serializers.CharField(source="route.name", read_only=True)
    created_by_name = drf_serializers.SerializerMethodField()

    class Meta:
        model = BusStopFare
        fields = [
            "id", "route", "route_name", "stop_name", "standard_amount",
            "term", "created_by", "created_by_name", "created_at", "updated_at"
        ]
        read_only_fields = ["created_by", "created_at", "updated_at"]

    def get_created_by_name(self, obj):
        if obj.created_by:
            return obj.created_by.get_full_name() or obj.created_by.username
        return None

    def create(self, validated_data):
        request = self.context.get("request")
        if request and request.user.is_authenticated:
            validated_data["created_by"] = request.user
        return super().create(validated_data)


class BusSubscriptionSerializer(drf_serializers.ModelSerializer):
    student_name = drf_serializers.SerializerMethodField()
    identifier = drf_serializers.SerializerMethodField()
    user_type = drf_serializers.SerializerMethodField()
    route_name = drf_serializers.SerializerMethodField()
    is_valid = drf_serializers.SerializerMethodField()
    created_by_name = drf_serializers.SerializerMethodField()
    allocated_fee = drf_serializers.SerializerMethodField()
    paid_fee = drf_serializers.SerializerMethodField()
    balance_fee = drf_serializers.SerializerMethodField()
    payment_status = drf_serializers.SerializerMethodField()
    last_payment_date = drf_serializers.SerializerMethodField()
    discount_amount = drf_serializers.DecimalField(max_digits=10, decimal_places=2, required=False, allow_null=True, default=Decimal('0.00'))
    discount_reason = drf_serializers.CharField(required=False, allow_blank=True, allow_null=True, default="")
    base_amount = drf_serializers.DecimalField(max_digits=10, decimal_places=2, required=False, allow_null=True, default=Decimal('0.00'))

    class Meta:
        model = BusSubscription
        fields = [
            "id", "user", "student_name", "identifier", "user_type",
            "route", "route_name",
            "academic_year", "status", "valid_from", "valid_until",
            "boarding_stop", "base_amount", "discount_amount", "discount_reason", "final_amount",
            "created_by", "created_by_name",
            "notes", "is_valid",
            "allocated_fee", "paid_fee", "balance_fee", "payment_status", "last_payment_date",
            "created_at", "updated_at",
        ]
        read_only_fields = ["created_at", "updated_at", "created_by", "final_amount"]

    def get_student_name(self, obj):
        return obj.user.get_full_name() or obj.user.username

    def get_identifier(self, obj):
        if hasattr(obj.user, "student_profile") and obj.user.student_profile:
            return obj.user.student_profile.student_id
        if hasattr(obj.user, "teaching_staff_profile") and obj.user.teaching_staff_profile:
            return obj.user.teaching_staff_profile.employee_id
        if hasattr(obj.user, "non_teaching_staff_profile") and obj.user.non_teaching_staff_profile:
            return obj.user.non_teaching_staff_profile.employee_id
        return obj.user.username

    def get_user_type(self, obj):
        if hasattr(obj.user, "student_profile"):
            return "Student"
        if hasattr(obj.user, "teaching_staff_profile"):
            return "Faculty"
        if hasattr(obj.user, "non_teaching_staff_profile"):
            return "Staff"
        return "User"

    def get_route_name(self, obj):
        return obj.route.name

    def get_is_valid(self, obj):
        return obj.is_valid

    def get_created_by_name(self, obj):
        if obj.created_by:
            return obj.created_by.get_full_name() or obj.created_by.username
        return None

    def create(self, validated_data):
        request = self.context.get("request")
        if request and request.user.is_authenticated:
            validated_data["created_by"] = request.user

        if validated_data.get("discount_amount") is None:
            validated_data["discount_amount"] = Decimal("0.00")
        if validated_data.get("discount_reason") is None:
            validated_data["discount_reason"] = ""

        base_amt = validated_data.get("base_amount")
        if (not base_amt or Decimal(str(base_amt)) == 0) and validated_data.get("route") and validated_data.get("boarding_stop"):
            stop_fare = BusStopFare.objects.filter(
                route=validated_data["route"],
                stop_name__iexact=validated_data["boarding_stop"].strip()
            ).first()
            if stop_fare:
                validated_data["base_amount"] = stop_fare.standard_amount

        return super().create(validated_data)

    def update(self, instance, validated_data):
        if "discount_amount" in validated_data and validated_data["discount_amount"] is None:
            validated_data["discount_amount"] = Decimal("0.00")
        if "discount_reason" in validated_data and validated_data["discount_reason"] is None:
            validated_data["discount_reason"] = ""
        return super().update(instance, validated_data)

    def _get_bus_fee_metrics(self, obj):
        if hasattr(obj, "_fee_metrics"):
            return obj._fee_metrics

        from campusflow_app.models import StudentFeeInvoice

        invoices = StudentFeeInvoice.objects.filter(
            student=obj.user,
            items__category__name__icontains="Bus"
        ).distinct()

        allocated = 0.0
        paid = 0.0
        last_payment = None

        for inv in invoices:
            bus_item = inv.items.filter(category__name__icontains="Bus").first()
            if not bus_item:
                continue
            item_allocated = float(bus_item.amount)
            allocated += item_allocated

            net_amount = float(inv.total_amount - inv.discount_amount)
            if net_amount > 0:
                paid_ratio = min(1.0, float(inv.paid_amount) / net_amount)
                paid += item_allocated * paid_ratio
            elif inv.status == "paid":
                paid += item_allocated

            latest_pay = inv.payments.order_by("-payment_date").first()
            if latest_pay:
                if not last_payment or latest_pay.payment_date > last_payment:
                    last_payment = latest_pay.payment_date

        balance = max(0.0, allocated - paid)
        target = allocated if allocated > 0 else float(obj.final_amount or 0)
        if paid >= target and target > 0:
            pay_status = "PAID"
        elif paid > 0:
            pay_status = "PARTIAL"
        else:
            pay_status = "UNPAID"

        obj._fee_metrics = {
            "allocated": round(allocated, 2),
            "paid": round(paid, 2),
            "balance": round(balance, 2),
            "payment_status": pay_status,
            "last_payment_date": last_payment.strftime("%Y-%m-%d %H:%M:%S") if last_payment else None
        }
        return obj._fee_metrics

    def get_allocated_fee(self, obj):
        return self._get_bus_fee_metrics(obj)["allocated"]

    def get_paid_fee(self, obj):
        return self._get_bus_fee_metrics(obj)["paid"]

    def get_balance_fee(self, obj):
        return self._get_bus_fee_metrics(obj)["balance"]

    def get_payment_status(self, obj):
        return self._get_bus_fee_metrics(obj)["payment_status"]

    def get_last_payment_date(self, obj):
        return self._get_bus_fee_metrics(obj)["last_payment_date"]


class BusAttendanceSerializer(drf_serializers.ModelSerializer):
    student_name = drf_serializers.SerializerMethodField()
    route_name   = drf_serializers.SerializerMethodField()

    class Meta:
        model = BusAttendance
        fields = ["id", "user", "student_name", "route", "route_name", "scanned_at", "device_id"]

    def get_student_name(self, obj):
        return obj.user.get_full_name() or obj.user.username

    def get_route_name(self, obj):
        return obj.route.name


class BusLiveLocationSerializer(drf_serializers.ModelSerializer):
    driver_name = drf_serializers.SerializerMethodField()
    route       = drf_serializers.SerializerMethodField()
    trail       = drf_serializers.SerializerMethodField()
    distance_km = drf_serializers.SerializerMethodField()
    last_seen   = drf_serializers.DateTimeField(source="updated_at")

    class Meta:
        model = BusLocation
        fields = ["id", "driver_name", "lat", "lng", "route", "trail", "distance_km", "last_seen"]

    def get_driver_name(self, obj):
        return obj.user.get_full_name() or obj.user.username

    def get_route(self, obj):
        if not obj.route:
            return None
        return {"id": obj.route.id, "name": obj.route.name, "stops": obj.route.stops}

    def get_trail(self, obj):
        if obj.route:
            trails = BusTrail.objects.filter(user=obj.user, route=obj.route).order_by("timestamp")
        else:
            cutoff = timezone.now() - timedelta(hours=12)
            trails = BusTrail.objects.filter(
                user=obj.user, route__isnull=True, timestamp__gte=cutoff
            ).order_by("timestamp")
        coords = [[t.lat, t.lng] for t in trails]
        unique = []
        for c in coords:
            if not unique or unique[-1] != c:
                unique.append(c)
        return unique

    def get_distance_km(self, obj):
        import math
        trail = self.get_trail(obj)
        if len(trail) < 2:
            return 0.0

        def haversine(la1, ln1, la2, ln2):
            la1, ln1, la2, ln2 = map(math.radians, [la1, ln1, la2, ln2])
            a = math.sin((la2-la1)/2)**2 + math.cos(la1)*math.cos(la2)*math.sin((ln2-ln1)/2)**2
            return 2 * math.asin(math.sqrt(a)) * 6_371_000

        total = sum(haversine(trail[i][0], trail[i][1], trail[i+1][0], trail[i+1][1])
                    for i in range(len(trail)-1))
        return round(total / 1000.0, 2)


class BusRouteSerializer(drf_serializers.ModelSerializer):
    driver_name = drf_serializers.SerializerMethodField()
    conductor_name = drf_serializers.SerializerMethodField()
    subscriber_count = drf_serializers.SerializerMethodField()
    stop_fares = drf_serializers.SerializerMethodField()

    class Meta:
        model = BusRoute
        fields = [
            "id", "name", "driver", "driver_name",
            "conductor", "conductor_name",
            "stops", "stop_fares", "is_active", "created_at", "subscriber_count",
        ]

    def get_driver_name(self, obj):
        if obj.driver:
            return obj.driver.get_full_name() or obj.driver.username
        return None

    def get_conductor_name(self, obj):
        if obj.conductor:
            return obj.conductor.get_full_name() or obj.conductor.username
        return None

    def get_subscriber_count(self, obj):
        return obj.subscriptions.filter(status="active").count()

    def get_stop_fares(self, obj):
        fares = obj.stop_fares.all()
        return [
            {
                "id": f.id,
                "stop_name": f.stop_name,
                "standard_amount": str(f.standard_amount),
                "term": f.term,
            }
            for f in fares
        ]

    def _sync_stop_fares(self, route, request):
        if not request:
            return
        term = request.data.get("term", "")

        if route.stops and isinstance(route.stops, list):
            for st in route.stops:
                if isinstance(st, dict):
                    stop_name = st.get("name")
                    amt = st.get("fare") if st.get("fare") is not None else st.get("amount")
                    if stop_name and amt is not None:
                        BusStopFare.objects.update_or_create(
                            route=route,
                            stop_name=stop_name.strip(),
                            term=st.get("term", term),
                            defaults={
                                "standard_amount": Decimal(str(amt)),
                                "created_by": request.user if request.user.is_authenticated else None,
                            }
                        )

        if "stop_fares" in request.data:
            fares_data = request.data.get("stop_fares", [])
            for sf in fares_data:
                stop_name = sf.get("stop_name") or sf.get("name")
                amt = sf.get("standard_amount") or sf.get("amount") or sf.get("fare")
                if stop_name and amt is not None:
                    BusStopFare.objects.update_or_create(
                        route=route,
                        stop_name=stop_name.strip(),
                        term=sf.get("term", term),
                        defaults={
                            "standard_amount": Decimal(str(amt)),
                            "created_by": request.user if request.user.is_authenticated else None,
                        }
                    )

    def create(self, validated_data):
        request = self.context.get("request")
        route = super().create(validated_data)
        self._sync_stop_fares(route, request)
        return route

    def update(self, instance, validated_data):
        request = self.context.get("request")
        route = super().update(instance, validated_data)
        self._sync_stop_fares(route, request)
        return route
