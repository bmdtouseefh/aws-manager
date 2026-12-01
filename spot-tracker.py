#!/usr/bin/env python3
"""
EC2 Spot Instance Cost Tracker
Tracks instances via terraform.tfstate and calculates spot pricing.

Usage:
  python3 spot-tracker.py start     # Record instance at launch (run after terraform apply)
  python3 spot-tracker.py stop      # Calculate cost on teardown (run before/during terraform destroy)
  python3 spot-tracker.py cost      # Show current running cost
  python3 spot-tracker.py history   # Show all past tracked instances

Workflow:
  make up        # terraform apply + track
  make down      # calculate cost + terraform destroy
  make cost      # running cost check
  make history   # all past instances
"""

import json
import os
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

try:
    from dotenv import load_dotenv

    load_dotenv(Path(__file__).parent / ".env")
except ImportError:
    pass

TRACKER_FILE = Path(__file__).parent / ".spot-tracker.json"
REGION = os.environ.get("AWS_REGION", "us-east-2")
EBS_GB = int(os.environ.get("EBS_GB", "45"))
EBS_PRICE_PER_GB_MONTH = 0.08
HOURS_PER_MONTH = 730


def run_aws(*args):
    """Run an AWS CLI command and return parsed JSON."""
    result = subprocess.run(
        ["aws"] + list(args) + ["--region", REGION, "--output", "json"],
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        return None
    try:
        return json.loads(result.stdout)
    except json.JSONDecodeError:
        return None


def load_tracker():
    if TRACKER_FILE.exists():
        return json.loads(TRACKER_FILE.read_text())
    return {"instances": []}


def save_tracker(data):
    TRACKER_FILE.write_text(json.dumps(data, indent=2, default=str))


def get_instance_from_tfstate():
    """Read current running instance from terraform.tfstate."""
    tfstate_path = Path(__file__).parent / "terraform.tfstate"
    if not tfstate_path.exists():
        print("ERROR: terraform.tfstate not found")
        sys.exit(1)

    state = json.loads(tfstate_path.read_text())
    for res in state.get("resources", []):
        if res.get("type") == "aws_instance":
            # Terraform >= 0.12: instances[].attributes
            for inst in res.get("instances", []):
                attrs = inst.get("attributes", {})
                if attrs.get("id"):
                    return {
                        "id": attrs["id"],
                        "instance_type": attrs["instance_type"],
                        "launch_time": attrs.get("launch_time", ""),
                        "public_ip": attrs.get("public_ip", ""),
                    }
            # Fallback for Terraform < 0.12: primary.attributes
            attrs = res.get("primary", {}).get("attributes", {})
            if attrs.get("id"):
                return {
                    "id": attrs["id"],
                    "instance_type": attrs["instance_type"],
                    "launch_time": attrs.get("launch_time", ""),
                    "public_ip": attrs.get("public_ip", ""),
                }
    return None


def get_instance_from_aws(instance_id):
    """Get instance state from AWS API."""
    data = run_aws(
        "ec2", "describe-instances",
        "--instance-ids", instance_id,
        "--query", "Reservations[0].Instances[0].{State:State.Name,InstanceType:InstanceType,LaunchTime:LaunchTime,PublicIp:PublicIpAddress}",
    )
    if data:
        data["id"] = instance_id
        return data
    return None


def get_spot_prices(instance_type, start_dt, end_dt):
    """Get spot price history for the window. Returns (sorted_prices, avg)."""
    data = run_aws(
        "ec2", "describe-spot-price-history",
        "--instance-types", instance_type,
        "--product-descriptions", "Linux/UNIX",
        "--start-time", start_dt.strftime("%Y-%m-%dT%H:%M:%S+00:00"),
        "--end-time", end_dt.strftime("%Y-%m-%dT%H:%M:%S+00:00"),
        "--query", "SpotPriceHistory[].{Timestamp:Timestamp,Price:SpotPrice}",
    )

    if not data:
        return [], 0

    prices = []
    for entry in data:
        prices.append(float(entry["Price"]))

    # Take the minimum price at each unique timestamp (your instance picks cheapest AZ)
    if not prices:
        return [], 0

    avg = min(prices)  # Spot picks the cheapest AZ
    return prices, avg


def parse_time(time_str):
    """Parse various ISO time formats."""
    if not time_str:
        return datetime.now(timezone.utc)
    ts = time_str.replace("Z", "+00:00")
    return datetime.fromisoformat(ts)


def format_duration(hours):
    """Format hours into human readable."""
    if hours >= 1:
        return f"{hours:.1f}h"
    mins = hours * 60
    return f"{mins:.0f}m"


def cmd_start():
    """Record a new instance launch."""
    inst = get_instance_from_tfstate()
    if not inst:
        print("No running instance found in terraform.tfstate.")
        print("Run this AFTER 'terraform apply' completes.")
        sys.exit(1)

    # Verify with AWS and get launch_time if missing from state
    aws_inst = get_instance_from_aws(inst["id"])
    if aws_inst:
        state = aws_inst.get("State", "?")
        if state == "terminated":
            print(f"Instance {inst['id']} is already terminated.")
            sys.exit(1)
        # Fill in launch_time from AWS if tfstate didn't have it
        if not inst.get("launch_time") and aws_inst.get("LaunchTime"):
            inst["launch_time"] = aws_inst["LaunchTime"]
    else:
        print(f"WARNING: Could not verify instance {inst['id']} with AWS API.")
        # Use current time as fallback
        if not inst.get("launch_time"):
            inst["launch_time"] = datetime.now(timezone.utc).isoformat()

    tracker = load_tracker()

    record = {
        "instance_id": inst["id"],
        "instance_type": inst["instance_type"],
        "launch_time": inst["launch_time"],
        "public_ip": inst.get("public_ip", ""),
        "tracked_at": datetime.now(timezone.utc).isoformat(),
        "stop_time": None,
        "duration_hours": None,
        "avg_spot_price": None,
        "total_cost": None,
        "ebs_cost": None,
    }

    tracker["instances"].append(record)
    save_tracker(tracker)

    launch = parse_time(inst["launch_time"])
    print(f"✓ Tracked instance {inst['id']} ({inst['instance_type']})")
    print(f"  Launch: {launch.strftime('%Y-%m-%d %H:%M UTC')}")
    print(f"  IP: {inst.get('public_ip', 'N/A')}")
    print(f"  → Run 'make down' when you teardown to calculate cost")


def cmd_stop():
    """Calculate cost on teardown."""
    tracker = load_tracker()
    if not tracker["instances"]:
        print("No instances tracked. Run 'make up' to track.")
        sys.exit(1)

    active = None
    for rec in reversed(tracker["instances"]):
        if rec["stop_time"] is None:
            active = rec
            break

    if not active:
        inst = get_instance_from_tfstate()
        if inst:
            print(f"Found running instance {inst['id']} but it wasn't tracked.")
            print("Run 'make up' (or 'python3 spot-tracker.py start') first.")
            sys.exit(1)
        print("No active instances to stop.")
        sys.exit(0)

    stop_time = datetime.now(timezone.utc)
    launch_time = parse_time(active["launch_time"])
    duration = stop_time - launch_time
    duration_hours = max(0.0, duration.total_seconds() / 3600)

    # Get spot prices for the window
    _, avg_price = get_spot_prices(
        active["instance_type"],
        launch_time,
        stop_time,
    )

    # Calculate costs
    spot_cost = duration_hours * avg_price if avg_price > 0 else None
    ebs_cost = duration_hours * EBS_GB * EBS_PRICE_PER_GB_MONTH / HOURS_PER_MONTH

    active["stop_time"] = stop_time.isoformat()
    active["duration_hours"] = round(duration_hours, 2)
    active["avg_spot_price"] = round(avg_price, 4) if avg_price else None
    active["total_cost"] = round(spot_cost + ebs_cost, 4) if spot_cost else None
    active["ebs_cost"] = round(ebs_cost, 4)

    save_tracker(tracker)

    print(f"\n  {'─' * 44}")
    print(f"  Instance: {active['instance_id']} ({active['instance_type']})")
    print(f"  Launch:   {launch_time.strftime('%Y-%m-%d %H:%M UTC')}")
    print(f"  Stopped:  {stop_time.strftime('%Y-%m-%d %H:%M UTC')}")
    print(f"  Duration: {format_duration(duration_hours)}")
    print(f"  {'─' * 44}")
    print(f"  Spot:     ${spot_cost:.2f}  (@ ${avg_price:.4f}/hr)")
    print(f"  EBS:      ${ebs_cost:.4f}  ({EBS_GB}GB gp3)")
    print(f"  {'─' * 44}")
    print(f"  Total:    ${spot_cost + ebs_cost:.2f}")
    print(f"  {'─' * 44}")


def cmd_cost():
    """Show running cost for active instance."""
    tracker = load_tracker()
    if not tracker["instances"]:
        print("No instances tracked.")
        sys.exit(1)

    active = None
    for rec in reversed(tracker["instances"]):
        if rec["stop_time"] is None:
            active = rec
            break

    if not active:
        print("No active instances.")
        sys.exit(0)

    # Check if still running
    aws_inst = get_instance_from_aws(active["instance_id"])
    if aws_inst and aws_inst.get("State") == "terminated":
        print(f"Instance {active['instance_id']} is terminated. Run 'make down' for cost report.")
        sys.exit(0)
    elif not aws_inst:
        print(f"Instance {active['instance_id']} not found in AWS. Run 'make down' for cost report.")
        sys.exit(0)

    launch_time = parse_time(active["launch_time"])
    now = datetime.now(timezone.utc)
    elapsed = max(0.0, (now - launch_time).total_seconds() / 3600)

    _, avg_price = get_spot_prices(active["instance_type"], launch_time, now)

    running_cost = elapsed * avg_price if avg_price > 0 else 0
    ebs_cost = elapsed * EBS_GB * EBS_PRICE_PER_GB_MONTH / HOURS_PER_MONTH

    print(f"  Instance: {active['instance_id']} ({active['instance_type']})")
    print(f"  Running:  {format_duration(elapsed)}")
    print(f"  Spot:     ${running_cost:.2f}/hr @ ${avg_price:.4f}/hr")
    print(f"  EBS:      ${ebs_cost:.4f}")
    print(f"  Total:    ${running_cost + ebs_cost:.2f}")


def cmd_history():
    """Show all tracked instances."""
    tracker = load_tracker()
    if not tracker["instances"]:
        print("No instances tracked yet.")
        sys.exit(0)

    print(f"\n  {'ID':<19} {'Type':<14} {'Launch':<20} {'Duration':>9} {'Spot/hr':>9} {'Total':>8}")
    print(f"  {'─' * 19} {'─' * 14} {'─' * 20} {'─' * 9} {'─' * 9} {'─' * 8}")

    for rec in tracker["instances"]:
        launch = parse_time(rec["launch_time"])
        launch_str = launch.strftime("%Y-%m-%d %H:%M")
        duration = format_duration(rec["duration_hours"]) if rec["duration_hours"] else "running"
        spot = f"${rec['avg_spot_price']:.3f}" if rec["avg_spot_price"] else "—"
        total = f"${rec['total_cost']:.2f}" if rec["total_cost"] else "—"

        print(f"  {rec['instance_id']:<19} {rec['instance_type']:<14} {launch_str:<20} {duration:>9} {spot:>9} {total:>8}")


def main():
    if len(sys.argv) < 2:
        print(__doc__)
        sys.exit(1)

    cmd = sys.argv[1].lower()
    commands = {
        "start": cmd_start,
        "stop": cmd_stop,
        "cost": cmd_cost,
        "history": cmd_history,
    }

    if cmd in commands:
        commands[cmd]()
    else:
        print(f"Unknown command: {cmd}")
        print("Commands: start, stop, cost, history")
        sys.exit(1)


if __name__ == "__main__":
    main()
