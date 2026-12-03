# Service "api": an ECS Fargate service behind an Application Load
# Balancer, with target-tracking autoscaling on average CPU. Tasks run in the
# private subnets; only the load balancer can reach them.

resource "aws_cloudwatch_log_group" "api" {
  name              = "/ecs/two-svc-staging-api"
  retention_in_days = 30
}

resource "aws_ecs_cluster" "api" {
  name = "two-svc-staging-api"

  setting {
    name  = "containerInsights"
    value = "enabled"
  }
}

# --- IAM roles -------------------------------------------------------------

data "aws_iam_policy_document" "api_assume" {
  statement {
    actions = ["sts:AssumeRole"]

    principals {
      type        = "Service"
      identifiers = ["ecs-tasks.amazonaws.com"]
    }
  }
}

# Execution role: pull the image and write logs. Nothing application-specific.
resource "aws_iam_role" "api_exec" {
  name               = "two-svc-staging-api-exec"
  assume_role_policy = data.aws_iam_policy_document.api_assume.json
}

resource "aws_iam_role_policy_attachment" "api_exec" {
  role       = aws_iam_role.api_exec.name
  policy_arn = "arn:aws:iam::aws:policy/service-role/AmazonECSTaskExecutionRolePolicy"
}

# Task role: the application's own identity. Grants attach least-privilege
# policies here; with no grants the task can reach nothing.
resource "aws_iam_role" "api_task" {
  name               = "two-svc-staging-api-task"
  assume_role_policy = data.aws_iam_policy_document.api_assume.json
}

data "aws_iam_policy_document" "api_grant_uploads" {
  statement {
    actions   = ["s3:GetObject", "s3:PutObject", "s3:DeleteObject"]
    resources = ["${aws_s3_bucket.uploads.arn}/*"]
  }

  statement {
    actions   = ["s3:ListBucket"]
    resources = [aws_s3_bucket.uploads.arn]
  }
}

resource "aws_iam_role_policy" "api_grant_uploads" {
  name   = "read_write-uploads"
  role   = aws_iam_role.api_task.id
  policy = data.aws_iam_policy_document.api_grant_uploads.json
}

# --- Task definition -------------------------------------------------------

resource "aws_ecs_task_definition" "api" {
  family                   = "two-svc-staging-api"
  requires_compatibilities = ["FARGATE"]
  network_mode             = "awsvpc"
  cpu                      = "256"
  memory                   = "512"
  execution_role_arn       = aws_iam_role.api_exec.arn
  task_role_arn            = aws_iam_role.api_task.arn

  container_definitions = jsonencode([
    {
      name      = "api"
      image     = var.api_image
      essential = true

      portMappings = [
        {
          containerPort = 3000
          protocol      = "tcp"
        }
      ]

      logConfiguration = {
        logDriver = "awslogs"
        options = {
          "awslogs-group"         = aws_cloudwatch_log_group.api.name
          "awslogs-region"        = "eu-west-1"
          "awslogs-stream-prefix" = "api"
        }
      }
    }
  ])
}

# --- Security groups -------------------------------------------------------

resource "aws_security_group" "api_alb" {
  name        = "infrapilot-ip-two-svc-staging-api-alb"
  description = "Load balancer for service api"
  vpc_id      = aws_vpc.main.id
}

resource "aws_security_group" "api_svc" {
  name        = "infrapilot-ip-two-svc-staging-api-svc"
  description = "Tasks for service api"
  vpc_id      = aws_vpc.main.id
}

resource "aws_vpc_security_group_ingress_rule" "api_alb_http" {
  security_group_id = aws_security_group.api_alb.id
  description       = "HTTP from the internet"
  cidr_ipv4         = "0.0.0.0/0"
  ip_protocol       = "tcp"
  from_port         = 80
  to_port           = 80
}

resource "aws_vpc_security_group_ingress_rule" "api_alb_https" {
  count = var.api_certificate_arn == null ? 0 : 1

  security_group_id = aws_security_group.api_alb.id
  description       = "HTTPS from the internet"
  cidr_ipv4         = "0.0.0.0/0"
  ip_protocol       = "tcp"
  from_port         = 443
  to_port           = 443
}

resource "aws_vpc_security_group_egress_rule" "api_alb_to_svc" {
  security_group_id            = aws_security_group.api_alb.id
  description                  = "To the api tasks"
  referenced_security_group_id = aws_security_group.api_svc.id
  ip_protocol                  = "tcp"
  from_port                    = 3000
  to_port                      = 3000
}

resource "aws_vpc_security_group_ingress_rule" "api_svc_from_alb" {
  security_group_id            = aws_security_group.api_svc.id
  description                  = "From the api load balancer"
  referenced_security_group_id = aws_security_group.api_alb.id
  ip_protocol                  = "tcp"
  from_port                    = 3000
  to_port                      = 3000
}

# Outbound HTTPS only: image pulls (registry and S3 layers, through the NAT
# gateway), CloudWatch Logs and other AWS APIs. DNS to the VPC resolver needs
# no rule: security groups do not filter it.
resource "aws_vpc_security_group_egress_rule" "api_svc_https" {
  security_group_id = aws_security_group.api_svc.id
  description       = "HTTPS out: image pulls, logs, AWS APIs"
  cidr_ipv4         = "0.0.0.0/0"
  ip_protocol       = "tcp"
  from_port         = 443
  to_port           = 443
}

# PostgreSQL out, to the orders database only.
resource "aws_vpc_security_group_egress_rule" "api_svc_to_orders" {
  security_group_id            = aws_security_group.api_svc.id
  description                  = "PostgreSQL to the orders database"
  referenced_security_group_id = aws_security_group.orders_db.id
  ip_protocol                  = "tcp"
  from_port                    = 5432
  to_port                      = 5432
}

# The orders database security group admits only this service.
resource "aws_vpc_security_group_ingress_rule" "api_to_orders" {
  security_group_id            = aws_security_group.orders_db.id
  description                  = "PostgreSQL from the api service"
  referenced_security_group_id = aws_security_group.api_svc.id
  ip_protocol                  = "tcp"
  from_port                    = 5432
  to_port                      = 5432
}

# --- Load balancer ---------------------------------------------------------

resource "aws_lb" "api" {
  name               = "ip-two-svc-staging-api"
  internal           = false
  load_balancer_type = "application"
  security_groups    = [aws_security_group.api_alb.id]
  subnets            = aws_subnet.public[*].id

  drop_invalid_header_fields = true
}

resource "aws_lb_target_group" "api" {
  name        = "ip-two-svc-staging-api"
  port        = 3000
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
resource "aws_lb_listener" "api_http" {
  load_balancer_arn = aws_lb.api.arn
  port              = 80
  protocol          = "HTTP"

  dynamic "default_action" {
    for_each = var.api_certificate_arn == null ? [1] : []
    content {
      type             = "forward"
      target_group_arn = aws_lb_target_group.api.arn
    }
  }

  dynamic "default_action" {
    for_each = var.api_certificate_arn == null ? [] : [1]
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

resource "aws_lb_listener" "api_https" {
  count = var.api_certificate_arn == null ? 0 : 1

  load_balancer_arn = aws_lb.api.arn
  port              = 443
  protocol          = "HTTPS"
  ssl_policy        = "ELBSecurityPolicy-TLS13-1-2-2021-06"
  certificate_arn   = var.api_certificate_arn

  default_action {
    type             = "forward"
    target_group_arn = aws_lb_target_group.api.arn
  }
}

# --- ECS service -----------------------------------------------------------

resource "aws_ecs_service" "api" {
  name            = "api"
  cluster         = aws_ecs_cluster.api.id
  task_definition = aws_ecs_task_definition.api.arn
  desired_count   = 2
  launch_type     = "FARGATE"

  network_configuration {
    subnets          = aws_subnet.private[*].id
    security_groups  = [aws_security_group.api_svc.id]
    assign_public_ip = false
  }

  load_balancer {
    target_group_arn = aws_lb_target_group.api.arn
    container_name   = "api"
    container_port   = 3000
  }

  # The service cannot register targets until a listener forwards to them.
  depends_on = [aws_lb_listener.api_http, aws_lb_listener.api_https]
}

# --- Autoscaling (target tracking on average CPU) --------------------------

resource "aws_appautoscaling_target" "api" {
  service_namespace  = "ecs"
  resource_id        = "service/${aws_ecs_cluster.api.name}/${aws_ecs_service.api.name}"
  scalable_dimension = "ecs:service:DesiredCount"
  min_capacity       = 2
  max_capacity       = 6
}

resource "aws_appautoscaling_policy" "api_cpu" {
  name               = "api-cpu"
  policy_type        = "TargetTrackingScaling"
  service_namespace  = aws_appautoscaling_target.api.service_namespace
  resource_id        = aws_appautoscaling_target.api.resource_id
  scalable_dimension = aws_appautoscaling_target.api.scalable_dimension

  target_tracking_scaling_policy_configuration {
    predefined_metric_specification {
      predefined_metric_type = "ECSServiceAverageCPUUtilization"
    }

    target_value = 50
  }
}
