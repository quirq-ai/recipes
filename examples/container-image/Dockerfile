# The container-image example: a static page served by busybox httpd on $PORT.
FROM busybox:1.37@sha256:5b0da975d434fb4475a57a353c505122dffbe8b066b7414a3a4391e20bc41028
COPY site/ /www/
CMD ["sh", "-c", "exec httpd -f -v -p 0.0.0.0:${PORT:-8080} -h /www"]
