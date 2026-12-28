# The container-image example: a static page served by busybox httpd on $PORT.
FROM busybox:1.37
COPY site/ /www/
CMD ["sh", "-c", "exec httpd -f -v -p 0.0.0.0:${PORT:-8080} -h /www"]
