# Service "worker": an ECS Fargate service behind an Application Load
# Balancer, with target-tracking autoscaling on average CPU. Tasks run in the
# private subnets; only the load balancer can reach them.

resource "aws_cloudwatch_log_group" "worker" {
  name              = "/ecs/two-svc-staging-worker"
  retention_in_days = 30
}

resource "aws_ecs_cluster" "worker" {
  name = "two-svc-staging-worker"

  setting {
    name  = "containerInsights"
    value = "enabled"
  }
}

# --- IAM roles -------------------------------------------------------------

data "aws_iam_policy_document" "worker_assume" {
  statement {
    actions = ["sts:AssumeRole"]

    principals {
      type        = "Service"
      identifiers = ["ecs-tasks.amazonaws.com"]
    }
  }
}

# Execution role: pull the image and write logs. Nothing application-specific.
resource "aws_iam_role" "worker_exec" {
  name               = "two-svc-staging-worker-exec"
  assume_role_policy = data.aws_iam_policy_document.worker_assume.json
}

resource "aws_iam_role_policy_attachment" "worker_exec" {
  role       = aws_iam_role.worker_exec.name
  policy_arn = "arn:aws:iam::aws:policy/service-role/AmazonECSTaskExecutionRolePolicy"
}

# Task role: the application's own identity. Grants attach least-privilege
# policies here; with no grants the task can reach nothing.
resource "aws_iam_role" "worker_task" {
  name               = "two-svc-staging-worker-task"
  assume_role_policy = data.aws_iam_policy_document.worker_assume.json
}

data "aws_iam_policy_document" "worker_grant_uploads" {
  statement {
    actions   = ["s3:GetObject"]
    resources = ["${aws_s3_bucket.uploads.arn}/*"]
  }

  statement {
    actions   = ["s3:ListBucket"]
    resources = [aws_s3_bucket.uploads.arn]
  }
}

resource "aws_iam_role_policy" "worker_grant_uploads" {
  name   = "read-uploads"
  role   = aws_iam_role.worker_task.id
  policy = data.aws_iam_policy_document.worker_grant_uploads.json
}

data "aws_iam_policy_document" "worker_grant_reports" {
  statement {
    actions   = ["s3:GetObject", "s3:PutObject", "s3:DeleteObject"]
    resources = ["${aws_s3_bucket.reports.arn}/*"]
  }

  statement {
    actions   = ["s3:ListBucket"]
    resources = [aws_s3_bucket.reports.arn]
  }
}

resource "aws_iam_role_policy" "worker_grant_reports" {
  name   = "read_write-reports"
  role   = aws_iam_role.worker_task.id
  policy = data.aws_iam_policy_document.worker_grant_reports.json
}

# --- Task definition -------------------------------------------------------

resource "aws_ecs_task_definition" "worker" {
  family                   = "two-svc-staging-worker"
  requires_compatibilities = ["FARGATE"]
  network_mode             = "awsvpc"
  cpu                      = "512"
  memory                   = "1024"
  execution_role_arn       = aws_iam_role.worker_exec.arn
  task_role_arn            = aws_iam_role.worker_task.arn

  container_definitions = jsonencode([
    {
      name      = "worker"
      image     = var.worker_image
      essential = true

      portMappings = [
        {
          containerPort = 8080
          protocol      = "tcp"
        }
      ]

      logConfiguration = {
        logDriver = "awslogs"
        options = {
          "awslogs-group"         = aws_cloudwatch_log_group.worker.name
          "awslogs-region"        = "eu-west-1"
          "awslogs-stream-prefix" = "worker"
        }
      }
    }
  ])
}

# --- Security groups -------------------------------------------------------

resource "aws_security_group" "worker_alb" {
  name        = "infrapilot-ip-two-svc-staging-worker-alb"
  description = "Load balancer for service worker"
  vpc_id      = aws_vpc.main.id
}

resource "aws_security_group" "worker_svc" {
  name        = "infrapilot-ip-two-svc-staging-worker-svc"
  description = "Tasks for service worker"
  vpc_id      = aws_vpc.main.id
}

resource "aws_vpc_security_group_ingress_rule" "worker_alb_http" {
  security_group_id = aws_security_group.worker_alb.id
  description       = "HTTP from within the VPC"
  cidr_ipv4         = "10.0.0.0/16"
  ip_protocol       = "tcp"
  from_port         = 80
  to_port           = 80
}

resource "aws_vpc_security_group_ingress_rule" "worker_alb_https" {
  count = var.worker_certificate_arn == null ? 0 : 1

  security_group_id = aws_security_group.worker_alb.id
  description       = "HTTPS from within the VPC"
  cidr_ipv4         = "10.0.0.0/16"
  ip_protocol       = "tcp"
  from_port         = 443
  to_port           = 443
}

resource "aws_vpc_security_group_egress_rule" "worker_alb_to_svc" {
  security_group_id            = aws_security_group.worker_alb.id
  description                  = "To the worker tasks"
  referenced_security_group_id = aws_security_group.worker_svc.id
  ip_protocol                  = "tcp"
  from_port                    = 8080
  to_port                      = 8080
}

resource "aws_vpc_security_group_ingress_rule" "worker_svc_from_alb" {
  security_group_id            = aws_security_group.worker_svc.id
  description                  = "From the worker load balancer"
  referenced_security_group_id = aws_security_group.worker_alb.id
  ip_protocol                  = "tcp"
  from_port                    = 8080
  to_port                      = 8080
}

# Outbound HTTPS only: image pulls (registry and S3 layers, through the NAT
# gateway), CloudWatch Logs and other AWS APIs. DNS to the VPC resolver needs
# no rule: security groups do not filter it.
resource "aws_vpc_security_group_egress_rule" "worker_svc_https" {
  security_group_id = aws_security_group.worker_svc.id
  description       = "HTTPS out: image pulls, logs, AWS APIs"
  cidr_ipv4         = "0.0.0.0/0"
  ip_protocol       = "tcp"
  from_port         = 443
  to_port           = 443
}

# PostgreSQL out, to the orders database only.
resource "aws_vpc_security_group_egress_rule" "worker_svc_to_orders" {
  security_group_id            = aws_security_group.worker_svc.id
  description                  = "PostgreSQL to the orders database"
  referenced_security_group_id = aws_security_group.orders_db.id
  ip_protocol                  = "tcp"
  from_port                    = 5432
  to_port                      = 5432
}

# The orders database security group admits only this service.
resource "aws_vpc_security_group_ingress_rule" "worker_to_orders" {
  security_group_id            = aws_security_group.orders_db.id
  description                  = "PostgreSQL from the worker service"
  referenced_security_group_id = aws_security_group.worker_svc.id
  ip_protocol                  = "tcp"
  from_port                    = 5432
  to_port                      = 5432
}

# --- Load balancer ---------------------------------------------------------

resource "aws_lb" "worker" {
  name               = "ip-two-svc-staging-worker"
  internal           = true
  load_balancer_type = "application"
  security_groups    = [aws_security_group.worker_alb.id]
  subnets            = aws_subnet.private[*].id

  drop_invalid_header_fields = true
}

resource "aws_lb_target_group" "worker" {
  name        = "ip-two-svc-staging-worker"
  port        = 8080
  protocol    = "HTTP"
  vpc_id      = aws_vpc.main.id
  target_type = "ip"

  health_check {
    path     = "/"
    protocol = "HTTP"
    matcher  = "200-399"
  }
}

# Port 80. Without a certificate it serves the app; with one it only
# redirects to HTTPS, so no request reaches the app unencrypted. One listener
# with a conditional action (not two counted listeners): setting the
# certificate later updates it in place instead of replacing it on port 80.
resource "aws_lb_listener" "worker_http" {
  load_balancer_arn = aws_lb.worker.arn
  port              = 80
  protocol          = "HTTP"

  dynamic "default_action" {
    for_each = var.worker_certificate_arn == null ? [1] : []
    content {
      type             = "forward"
      target_group_arn = aws_lb_target_group.worker.arn
    }
  }

  dynamic "default_action" {
    for_each = var.worker_certificate_arn == null ? [] : [1]
    content {
      type = "redirect"

      redirect {
        port        = "443"
        protocol    = "HTTPS"
        status_code = "HTTP_301"
      }
    }
  }
}

resource "aws_lb_listener" "worker_https" {
  count = var.worker_certificate_arn == null ? 0 : 1

  load_balancer_arn = aws_lb.worker.arn
  port              = 443
  protocol          = "HTTPS"
  ssl_policy        = "ELBSecurityPolicy-TLS13-1-2-2021-06"
  certificate_arn   = var.worker_certificate_arn

  default_action {
    type             = "forward"
    target_group_arn = aws_lb_target_group.worker.arn
  }
}

# --- ECS service -----------------------------------------------------------

resource "aws_ecs_service" "worker" {
  name            = "worker"
  cluster         = aws_ecs_cluster.worker.id
  task_definition = aws_ecs_task_definition.worker.arn
  desired_count   = 1
  launch_type     = "FARGATE"

  network_configuration {
    subnets          = aws_subnet.private[*].id
    security_groups  = [aws_security_group.worker_svc.id]
    assign_public_ip = false
  }

  load_balancer {
    target_group_arn = aws_lb_target_group.worker.arn
    container_name   = "worker"
    container_port   = 8080
  }

  # The service cannot register targets until a listener forwards to them.
  depends_on = [aws_lb_listener.worker_http, aws_lb_listener.worker_https]
}

# --- Autoscaling (target tracking on average CPU) --------------------------

resource "aws_appautoscaling_target" "worker" {
  service_namespace  = "ecs"
  resource_id        = "service/${aws_ecs_cluster.worker.name}/${aws_ecs_service.worker.name}"
  scalable_dimension = "ecs:service:DesiredCount"
  min_capacity       = 1
  max_capacity       = 2
}

resource "aws_appautoscaling_policy" "worker_cpu" {
  name               = "worker-cpu"
  policy_type        = "TargetTrackingScaling"
  service_namespace  = aws_appautoscaling_target.worker.service_namespace
  resource_id        = aws_appautoscaling_target.worker.resource_id
  scalable_dimension = aws_appautoscaling_target.worker.scalable_dimension

  target_tracking_scaling_policy_configuration {
    predefined_metric_specification {
      predefined_metric_type = "ECSServiceAverageCPUUtilization"
    }

    target_value = 60
  }
}
