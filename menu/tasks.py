from celery import shared_task
from django.utils import timezone
from django.conf import settings
from django.db.models import Q
from .models import Order, DriverProfile, OrderEvent, OrderStatus
from addresses.models import DriverLocation
from .websocket_utils import (
    broadcast_to_order_group, 
    broadcast_to_branch,
    broadcast_to_admins,
    notify_order_cancelled,
    notify_order_ready,
    broadcast_to_specific_drivers,
    broadcast_order_info_to_specific_drivers
)
from menu.services.order_cancel import cancel_order, ACTORS
# from addresses.events import *
from .events import ORDER_DRIVER_NOT_FOUND, ORDER_DRIVER_ASSIGNED
from addresses.utils.calculation_utils import find_nearest_available_drivers
import logging
from authflow.services.phone_number import get_phone_number
from accounts.models import User
from addresses.models import Address

logger = logging.getLogger(__name__)

def mark_order_failed(order_id):
    """Alert admins that driver matching exhausted all retries — needs manual assignment."""
    try:
        order = Order.objects.select_related('branch').get(id=order_id)
    except Order.DoesNotExist:
        logger.error(f"Order {order_id} not found for mark_order_failed")
        return

    OrderEvent.objects.create(
        order=order,
        event_type='driver_matching_failed',
        actor_type='system',
        metadata={'reason': 'no_drivers_after_max_retries'},
    )

    broadcast_to_admins({
        'event': 'driver_matching_exhausted',
        'order_id': order.id,
        'order_number': order.order_number,
        'branch_id': order.branch_id,
        'message': (
            f"No drivers found for order #{order.order_number} "
            "after max retries — needs manual assignment."
        ),
    })

# ===== TIMEOUT TASKS =====

@shared_task(name='orders.check_branch_confirmation_timeout')
def check_branch_confirmation_timeout(order_id):
    """
    Check if branch confirmed the order within timeout period
    Called after BRANCH_CONFIRMATION_TIMEOUT seconds from order creation
    """
    try:
        order = Order.objects.select_related('branch', 'orderer').get(id=order_id)
        old_status = order.status
        
        # If still pending, cancel it
        if old_status == OrderStatus.PENDING:
            logger.info(f"Order {order.id} timed out - branch did not confirm")

            try: # add retry logic
                # cancelled_by="system"
                cancel_order(order, ACTORS.BRANCH, "Restaurant did not respond in time")
            except Exception as exc:
                return f"Failed to cancle {order.id}, from branch timeout"
            
            return f"Order {order.id} cancelled due to branch timeout"
        
        return f"Order {order.id} was already confirmed/cancelled"
        
    except Order.DoesNotExist:
        logger.error(f"Order {order_id} not found for timeout check")
        return None


@shared_task(name='orders.check_payment_timeout')
def check_payment_timeout(order_id):
    """
    Check if payment was completed within timeout period
    Called after PAYMENT_TIMEOUT seconds from order confirmation
    """
    try:
        order = Order.objects.select_related('branch', 'orderer').get(id=order_id)
        old_status = order.status
        
        # If still waiting for payment, cancel it
        if old_status in [OrderStatus.PAYMENT_PENDING]:
            logger.info(f"Order {order.id} timed out - payment not completed")

            try: # add retry logic
                # cancelled_by="system"
                cancel_order(order, ACTORS.BRANCH, "Payment not completed in time")
            except Exception as exc:
                return f"Failed to cancle {order.id}, from payment timeout"
            
            return f"Order {order.id} cancelled due to payment timeout"
        
        return f"Order {order.id} payment was completed"
        
    except Order.DoesNotExist:
        logger.error(f"Order {order_id} not found for payment timeout check")
        return None


@shared_task(name='orders.check_driver_acceptance_timeout')
def check_driver_acceptance_timeout(order_id, driver_id):
    """
    Check if driver accepted the order within timeout period
    If not, find next available driver
    """
    try:
        order = Order.objects.select_related('branch', 'driver').get(id=order_id)
        
        # If still waiting for this driver
        if order.status == OrderStatus.DRIVER_ASSIGNED and order.driver_id == driver_id:
            logger.info(f"Driver {driver_id} timed out for order {order.id}")
            
            # Log event
            OrderEvent.objects.create(
                order=order,
                event_type='driver_rejected',
                actor_type='system',
                metadata={
                    'reason': 'timeout',
                    'driver_id': driver_id
                }
            )

            # Reset order status
            order.driver = None
            order.status = OrderStatus.READY
            order.save(update_fields=["driver", "status", "last_modified_at"])

            # Update driver
            DriverProfile.objects.filter(id=driver_id).update(
                is_available = True, current_order = None
            )
            
            # Try to find another driver
            find_and_assign_driver.delay(order_id, excluded_driver_ids=[driver_id])

            broadcast_to_admins({
                'event': 'driver_acceptance_timeout',
                'order_id': order.id,
                'order_number': order.order_number,
                'driver_id': driver_id,
                'message': (
                    f"Driver {driver_id} did not accept order #{order.order_number} "
                    "in time — searching for another driver."
                ),
            })
            
            return f"Driver {driver_id} timed out, finding alternative"
        
        return f"Order {order.id} was already accepted/cancelled"
        
    except Order.DoesNotExist:
        logger.error(f"Order {order_id} not found for driver timeout check")
        return None


@shared_task(name='orders.check_driver_pickup_timeout')
def check_driver_pickup_timeout(order_id):
    """
    Check if driver picked up the order within reasonable time
    """
    try:
        order = Order.objects.select_related('branch', 'driver').get(id=order_id)
        
        # If still not picked up
        if order.status in [OrderStatus.DRIVER_ASSIGNED, OrderStatus.READY]:
            logger.warning(f"Driver taking too long to pickup order {order.id}")
            
            # Could reassign or notify support
            # For now, just log and notify
            broadcast_to_order_group(order.id, {
                'type': 'order.warning',
                'message': 'Driver is taking longer than expected. We are monitoring the situation.'
            })

            OrderEvent.objects.create(
                order=order,
                event_type='pickup_delayed',
                actor_type='system',
                metadata={'driver_id': order.driver_id, 'status': order.status},
            )

            broadcast_to_admins({
                'event': 'driver_pickup_delayed',
                'order_id': order.id,
                'order_number': order.order_number,
                'driver_id': order.driver_id,
                'status': order.status,
                'message': f"Order #{order.order_number} pickup is taking longer than expected.",
            })
            
            return f"Pickup delay warning sent for order {order.id}"
        
        return f"Order {order.id} was picked up"
        
    except Order.DoesNotExist:
        logger.error(f"Order {order_id} not found for pickup timeout check")
        return None


# ===== DRIVER MATCHING TASKS =====

@shared_task(name='orders.find_and_assign_driver')
def find_and_assign_driver(order_id, excluded_driver_ids=None, retry_count=0):
    """
    Find nearest available driver and assign to order
    """
    if retry_count >= settings.MAX_RETRIES:
        logger.info("order failed")
        mark_order_failed(order_id)
        return "No drivers found after max retries"
    try:
        logger.info("finding driver")
        order = Order.objects.select_related(
            'branch__business',
            'branch__primary_agent__user',
            'orderer__user'
        ).get(id=order_id)
        default_address:Address = order.orderer.default_address
        order_user:User = order.orderer.user
        
        if order.status != OrderStatus.READY:
            logger.info(f"Order {order.id} is not ready for driver assignment")
            return None
        
        # Get branch location
        branch_location = order.branch.location

        if not order.branch.location:
            logger.error(f"Branch {order.branch.id} has no location")
            return "Branch has no location"
        
        # Find nearest drivers
        available_drivers = find_nearest_available_drivers(
            branch_location,
            max_drivers=settings.MAX_DRIVERS_TO_NOTIFY
        )
        
        # Filter out excluded drivers
        if excluded_driver_ids:
            available_drivers = [
                (driver, distance) for driver, distance in available_drivers
                if driver.id not in excluded_driver_ids
            ]
        
        if not available_drivers:
            logger.error(f"No available drivers found for order {order.id}")
            
            # Notify customer
            broadcast_to_order_group(order.id, {
                'type': ORDER_DRIVER_NOT_FOUND,
                'message': 'No available drivers nearby. Still searching...'
            })
            
            # Retry after 2 minutes
            find_and_assign_driver.apply_async(
                args=[order_id, excluded_driver_ids, retry_count + 1],
                countdown=settings.DRIVER_RETRY_DELAY
            )
            return "No drivers available, will retry"
        
        # Assign to nearest driver
        driver, distance = available_drivers[0]
        
        order.driver = driver
        order.status = OrderStatus.DRIVER_ASSIGNED
        order.assigned_at = timezone.now()
        order.save(update_fields=['driver', 'status', 'assigned_at', 'last_modified_at'])
        
        # Update driver status
        driver.is_available = False
        driver.current_order = order
        driver.save(update_fields=['is_available', 'current_order'])
        
        # Log event
        OrderEvent.objects.create(
            order=order,
            event_type='driver_assigned',
            actor_type='system',
            old_status='ready',
            new_status='driver_assigned',
            metadata={
                'driver_id': driver.id,
                'distance_km': float(distance),
                "restaurant_name": f"{order.branch.business.business_name} - {order.branch.name}",
                "restaurant_phone": get_phone_number(order.branch.primary_agent.user),
                "restaurant_address": order.branch.address,
                'customer_phone': get_phone_number(order_user),
                'customer_destination': {
                    'lat': default_address.location.y,
                    'lng': default_address.location.x,
                },
                "customer_note": "I need it fast",
                "delivery_address": default_address.address,
                "time_to_accept": settings.DRIVER_ACCEPTANCE_TIMEOUT,
            }
        )
        
        # Notify driver
        broadcast_order_info_to_specific_drivers([driver.id], {
            'type': ORDER_DRIVER_ASSIGNED,
            'order_id': order.id,
            'order_number': order.order_number,
            'branch': {
                'name': order.branch.name,
                'location': {
                    'lat': order.branch.location.y,
                    'lng': order.branch.location.x
                },
                "restaurant_name": f"{order.branch.business.business_name} - {order.branch.name}",
                "restaurant_phone": get_phone_number(order.branch.primary_agent.user),
                "restaurant_address": order.branch.address,
            },
            'distance_km': float(distance),
            'message': f'New order #{order.order_number} assigned to you!',
            'customer_name': order.orderer.name,
            'customer_phone': get_phone_number(order_user),
            'customer_destination': {
                'lat': default_address.location.y,
                'lng': default_address.location.x,
            },
            "customer_note": "I need it fast",
            "delivery_address": default_address.address,
        })
        
        # Notify customer and branch
        from .websocket_utils import notify_driver_assigned
        notify_driver_assigned(order)
        
        # Start driver acceptance timeout
        check_driver_acceptance_timeout.apply_async(
            args=[order.id, driver.id],
            countdown=settings.DRIVER_ACCEPTANCE_TIMEOUT
        )
        
        logger.info(f"Driver {driver.id} assigned to order {order.id}")
        return f"Driver {driver.id} assigned to order {order.id}"
        
    except Order.DoesNotExist:
        logger.error(f"Order {order_id} not found for driver assignment")
        return None


@shared_task(name='orders.notify_multiple_drivers')
def notify_multiple_drivers(order_id, driver_ids):
    """
    Notify multiple drivers about an available order (alternative approach)
    First to accept wins
    """
    try:
        order = Order.objects.select_related('branch').get(id=order_id)
        
        # Broadcast to specific drivers
        broadcast_to_specific_drivers(driver_ids, {
            'type': 'order.available',
            'order_id': order.id,
            'order_number': order.order_number,
            'branch': {
                'name': order.branch.name,
                'location': {
                    'lat': order.branch.location.y,
                    'lng': order.branch.location.x
                }
            },
            'message': f'Order #{order.order_number} is available for pickup!'
        })
        
        return f"Notified {len(driver_ids)} drivers about order {order.id}"
        
    except Order.DoesNotExist:
        return None


# ===== PERIODIC CLEANUP TASKS =====

@shared_task(name='drivers.cleanup_stale_driver_locations')
def cleanup_stale_driver_locations():
    """
    Mark stale driver locations as offline
    Runs every 5 minutes via Celery Beat
    """
    stale_threshold = timezone.now() - timezone.timedelta(
        seconds=settings.DRIVER_LOCATION_STALE_THRESHOLD
    )
    
    # Mark stale locations as offline
    stale_count = DriverLocation.objects.filter(
        is_online=True,
        last_updated__lt=stale_threshold
    ).update(is_online=False)
    
    # Also update driver profiles
    DriverProfile.objects.filter(
        is_online=True,
        last_location_update__lt=stale_threshold
    ).update(is_online=False, is_available=False)
    
    logger.info(f"Marked {stale_count} stale driver locations as offline")
    return f"Cleaned up {stale_count} stale locations"


@shared_task(name='orders.check_all_payment_timeouts')
def check_all_payment_timeouts():
    """
    Check all orders waiting for payment
    Runs every minute via Celery Beat
    """
    timeout_threshold = timezone.now() - timezone.timedelta(
        seconds=settings.PAYMENT_TIMEOUT
    )
    
    # Find orders stuck in payment_pending or confirmed
    stuck_orders = Order.objects.filter(
        Q(status=OrderStatus.PAYMENT_PENDING),# | Q(status='confirmed'),
        sale__created_at__lt=timeout_threshold,
        sale__status="pending",
    )
    
    cancelled_count = 0
    for order in stuck_orders:
        # Cancel the order
        try: # add retry logic
            # cancelled_by="system"
            cancel_order(order, ACTORS.BRANCH, "Payment not completed in time")
        except Exception as exc:
            logger.info(f"Failed to cancle {order.id}, from payment timeout", ":", str(exc))
            continue
        
        cancelled_count += 1
    
    logger.info(f"Cancelled {cancelled_count} orders due to payment timeout")

    if cancelled_count:
        broadcast_to_admins({
            'event': 'payment_timeout_sweep',
            'cancelled_count': cancelled_count,
            'message': (
                f"{cancelled_count} order(s) cancelled this sweep due to payment timeout — "
                "repeated spikes here may indicate a payment provider issue."
            ),
        })

    return f"Cancelled {cancelled_count} orders"


# ===== PAYMENT VERIFICATION TASKS =====
# #:broken
@shared_task(name='orders.verify_payment_status')
def verify_payment_status(order_id):
    """
    Verify payment status with the order's payment gateway (if webhook failed)
    """
    try:
        from payments.integrations.client import get_payment_client

        order = Order.objects.select_related("sale").get(id=order_id)

        if not order.sale_id:
            return "No payment reference"

        gateway_client = get_payment_client(order.sale.payment_source)
        result = gateway_client.verify_transaction(order.sale.gateway_reference)

        if result.get('status') and (result.get('data') or {}).get('status') == 'success':
            # Payment successful, update order
            if order.status in [OrderStatus.PAYMENT_PENDING]:
                order.status = OrderStatus.PENDING
                order.sale.status = "in_escrow"
                order.sale.save(update_fields=["status", "updated_at"])
                order.save(update_fields=['status', 'last_modified_at'])

                # Notify all parties
                from .websocket_utils import notify_payment_completed
                notify_payment_completed(order)

                logger.info(f"Payment verified for order {order.id}")
                return f"Payment verified for order {order.id}"

        return f"Payment not completed for order {order.id}"

    except Order.DoesNotExist:
        return f"Order {order_id} not found"
    except Exception as e:
        logger.error(f"Error verifying payment for order {order_id}: {e}")
        return f"Error: {str(e)}"
